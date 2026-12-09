#!/usr/bin/env python3
"""mango chess screen overlay.

reads the chess board straight off the screen, keeps a live position,
runs a local stockfish, and draws the best move over the board in a
click-through always-on-top window.

no browser extension, no clipboard, no tampermonkey.

run:  python overlay.py
deps: python 3.10+, stockfish binary (https://stockfishchess.org/download/)
"""

from __future__ import annotations

import ctypes
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, font as tkfont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import vision
import debuglog
from humanize import Humanizer, ctx_from_fen, MATE

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
TEMPLATES_PATH = os.path.join(HERE, "templates.json")

TRANSPARENT = "#010203"
ARROW_COLORS = ["#00c853", "#ffaa00", "#508cff", "#c878ff", "#ff5a5a"]
HUMAN_MIN_MULTIPV = 5  # candidate pool the humanizer needs to pick a worse move from

DEFAULT_CONFIG = {
    "board_rect": None,
    "flipped": False,
    "engine_path": "",
    "depth": 14,
    "multipv": 2,
    "my_color": "w",
    "only_my_turn": True,
    "poll_ms": 250,
    "show_arrows": True,
    "auto_move": False,
    "logging": True,
    # locate the board from its nine-line grid signature on calibrate/learn and
    # when live reads start failing. see vision.autocalibrate.
    "auto_align": True,
    # play a rated human move instead of the engine's first choice, after a
    # human think time. see humanize.py.
    "humanize": False,
    "human_rating": 1800,
}


def square_screen_xy(square: str, rect, flipped: bool) -> tuple[int, int]:
    file_idx = ord(square[0]) - 97
    rank = int(square[1]) - 1
    row = 7 - rank
    col = file_idx
    if flipped:
        row = 7 - row
        col = 7 - col
    x, y, w, h = rect
    return int(x + (col + 0.5) * w / 8.0), int(y + (row + 0.5) * h / 8.0)


def click_screen(x: int, y: int) -> None:
    user32 = ctypes.windll.user32
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    user32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.02)
    user32.mouse_event(0x0004, 0, 0, 0, 0)


def click_promotion(to_sq: str, promo: str, rect, flipped: bool) -> None:
    order = ["q", "r", "b", "n"]
    idx = order.index(promo) if promo in order else 0
    rank = int(to_sq[1])
    if rank == 8:
        target = f"{to_sq[0]}{8 - idx}"
    elif rank == 1:
        target = f"{to_sq[0]}{1 + idx}"
    else:
        return
    px, py = square_screen_xy(target, rect, flipped)
    time.sleep(0.12)
    click_screen(px, py)

PIECE_NAME = {
    "K": "king", "Q": "queen", "R": "rook", "B": "bishop", "N": "knight", "P": "pawn",
}


# ---------------------------------------------------------------- engine

class UciEngine:
    def __init__(self, path: str, on_line, gen: int = 0):
        self.path = path
        self.on_line = on_line
        self.gen = gen
        self.proc: subprocess.Popen[str] | None = None
        self.lock = threading.Lock()
        self.ready = False
        self._closed = False

    def _emit(self, line: str) -> None:
        """tag every message with this engine's generation.

        the reader thread of a discarded engine must never be able to steer
        the app: it would report `ready`/`exit` for a process nobody owns and
        trigger a restart storm (two engines respawning each other).
        """
        self.on_line((self.gen, line))

    def start(self) -> None:
        flags = 0
        info = None
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW
            info = subprocess.STARTUPINFO()
            info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        self.proc = subprocess.Popen(
            [self.path], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1,
            creationflags=flags, startupinfo=info,
        )
        proc = self.proc
        threading.Thread(target=self._read_loop, args=(proc,), daemon=True).start()
        self.send("uci")

    def _read_loop(self, proc) -> None:
        # hold a local reference: self.proc is replaced when the app restarts
        # the engine, and reading the *new* process from the *old* thread was
        # how two readers ended up on one pipe.
        assert proc.stdout
        try:
            for line in proc.stdout:
                line = line.rstrip("\r\n")
                if line:
                    self._emit(line)
        except Exception as exc:
            self._emit(f"__error__ {exc}")
        finally:
            self._emit("__exit__")

    def send(self, cmd: str) -> None:
        with self.lock:
            proc = self.proc
            if not proc or not proc.stdin or proc.poll() is not None:
                return
            try:
                proc.stdin.write(cmd + "\n")
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                # writing to a pipe whose process just died is expected during
                # a restart; report it without tearing the engine down.
                self._emit(f"__error__ {exc}")

    def alive(self) -> bool:
        """True while the engine process is running."""
        return self.proc is not None and self.proc.poll() is None

    def analyze(self, fen: str, depth: int, multipv: int) -> None:
        self.send("stop")
        self.send(f"setoption name MultiPV value {multipv}")
        self.send(f"position fen {fen}")
        self.send(f"go depth {depth}")

    def stop(self) -> None:
        self.send("stop")

    def quit(self) -> None:
        try:
            self.send("quit")
        except Exception:
            pass
        if self.proc:
            try:
                self.proc.wait(timeout=1.5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass


def parse_info(line: str) -> dict:
    out = {"depth": 0, "multipv": 1, "score": None, "pv": []}
    t = line.split()
    i = 1
    while i < len(t):
        tok = t[i]
        if tok == "depth" and i + 1 < len(t):
            try:
                out["depth"] = int(t[i + 1])
            except ValueError:
                pass
            i += 2
        elif tok == "multipv" and i + 1 < len(t):
            try:
                out["multipv"] = int(t[i + 1])
            except ValueError:
                pass
            i += 2
        elif tok == "score" and i + 2 < len(t):
            kind = t[i + 1]
            try:
                val = int(t[i + 2])
            except ValueError:
                val = 0
            out["score"] = {"kind": kind, "val": val}
            i += 3
        elif tok == "pv":
            out["pv"] = t[i + 1:]
            break
        else:
            i += 1
    return out


def format_score(score: dict | None, turn: str) -> str:
    if not score:
        return "--"
    sign = -1 if turn == "b" else 1
    val = score["val"] * sign
    if score["kind"] == "mate":
        return f"M{val}" if val > 0 else f"-M{abs(val)}"
    v = val / 100.0
    return f"+{v:.2f}" if v >= 0 else f"{v:.2f}"


def format_move(uci: str | None) -> str:
    if not uci or len(uci) < 4:
        return "--"
    promo = f"={uci[4].upper()}" if len(uci) > 4 else ""
    return f"{uci[0:2]}-{uci[2:4]}{promo}"


# ---------------------------------------------------------------- fen

def side_in_check(grid, color: str) -> bool:
    """is `color`'s king attacked by the other side on this grid?"""
    king = "K" if color == "w" else "k"
    kr = kc = None
    for r in range(8):
        for c in range(8):
            if grid[r][c] == king:
                kr, kc = r, c
                break
        if kr is not None:
            break
    if kr is None:
        return False
    enemy = "w" if color == "b" else "b"
    target = f"{chr(97 + kc)}{8 - kr}"
    for r in range(8):
        for c in range(8):
            p = grid[r][c]
            if not p or p.isupper() != (enemy == "w"):
                continue
            if move_legal_on_grid(grid, f"{chr(97 + c)}{8 - r}", target, enemy):
                return True
    return False


PIECE_LIMITS = {"P": 8, "N": 10, "B": 10, "R": 10, "Q": 9}
# Stockfish 19 aborts ("More than 32 pieces on the board") above this.
MAX_PIECES = 32


def position_playable(grid, turn: str) -> tuple[bool, str]:
    """Can Stockfish analyze this position, or will it abort?

    Stockfish 16+ *exits* on an impossible position ("CRITICAL ERROR: ...
    Unsupported position. BLACK has more than 8 pawns"), which used to kill
    the engine mid-game and leave the overlay with no suggestions at all. So
    every FEN is validated here before it is ever sent.
    """
    if grid is None:
        return False, "no board"
    counts: dict[str, int] = {}
    for row in grid:
        for p in row:
            if p:
                counts[p] = counts.get(p, 0) + 1

    total = sum(counts.values())
    if total > MAX_PIECES:
        return False, f"{total} pieces on the board"

    if counts.get("K", 0) != 1:
        return False, f"white kings={counts.get('K', 0)}"
    if counts.get("k", 0) != 1:
        return False, f"black kings={counts.get('k', 0)}"
    for piece, limit in PIECE_LIMITS.items():
        for key in (piece, piece.lower()):
            if counts.get(key, 0) > limit:
                return False, f"too many {key} ({counts.get(key)})"
    for c in range(8):
        if grid[0][c] in ("P", "p"):
            return False, "pawn on rank 8"
        if grid[7][c] in ("P", "p"):
            return False, "pawn on rank 1"

    # the side that is NOT to move cannot already be in check
    other = "b" if turn == "w" else "w"
    if side_in_check(grid, other):
        return False, f"{other} in check but {turn} to move"
    return True, ""


# blocker preference for doubtful squares: knights first (10 allowed, never
# blocked, no castling or en-passant side effects), then the other minor pieces,
# and pawns last because they are the scarcest.
BLOCKER_ORDER = ("N", "B", "R", "Q", "P")


def _piece_counts(grid) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in grid:
        for p in row:
            if p:
                counts[p] = counts.get(p, 0) + 1
    return counts


def add_doubt_blockers(grid, doubt, turn: str):
    """Grid where unclassified empty squares hold a blocker.

    Blockers belong to the side *not* to move, so their own king can never end
    up in an illegal self-check. Their type is chosen against PIECE_LIMITS: the
    first version always used pawns, and two doubtful squares on the second rank
    turned a legal start position into ten black pawns, which Stockfish rejects
    by exiting ("Unsupported position"). That killed the engine after every
    read that had a doubtful square.
    """
    g = [list(row) for row in grid]
    if not doubt:
        return g
    counts = _piece_counts(grid)
    black = turn == "w"
    # Stockfish 19 refuses more than 32 pieces outright, so the blockers are
    # spent from the same budget. Near the opening there is nothing to spend:
    # every doubtful square then stays empty and the legality gate in
    # move_legal_on_grid is what keeps arrows off those squares.
    budget = MAX_PIECES - sum(counts.values())
    if budget <= 0:
        return g
    free = {}
    for kind in BLOCKER_ORDER:
        used = counts.get(kind.lower() if black else kind, 0)
        free[kind] = max(0, PIECE_LIMITS[kind] - used)
    for r, c in sorted(doubt):
        if budget <= 0:
            break
        if not (0 <= r < 8 and 0 <= c < 8):
            continue
        if g[r][c]:
            continue
        chosen = None
        for kind in BLOCKER_ORDER:
            if free[kind] <= 0:
                continue
            # a pawn on rank 1 or 8 is an illegal FEN
            if kind == "P" and r in (0, 7):
                continue
            chosen = kind
            break
        if chosen is None:
            # no capacity left for any type: leave it empty.
            continue
        free[chosen] -= 1
        budget -= 1
        g[r][c] = chosen.lower() if black else chosen
    return g


def build_fen(grid, turn: str, castling: str, ep: str, half: int, full: int,
              doubt=None) -> str:
    """FEN for the engine.

    `doubt` lists squares we could not classify: they look empty in `grid`, so
    the engine would happily route a piece through them. They are replaced by a
    blocker of the side *not* to move — the engine then sees the square as
    occupied and can never suggest a move that passes through it.
    """
    g = add_doubt_blockers(grid, doubt, turn)
    placement = vision.grid_to_placement(g)
    fen = f"{placement} {turn} {castling} {ep} {half} {full}"
    if doubt:
        ok, _why = fen_playable(fen)
        if not ok:
            # the blockers themselves broke the position (no capacity left for
            # that piece type). a playable position without blockers is worth
            # more than no analysis at all: move_legal_on_grid still refuses
            # every arrow whose path crosses a doubtful square.
            plain = f"{vision.grid_to_placement(grid)} {turn} {castling} {ep} {half} {full}"
            ok2, _why2 = fen_playable(plain)
            if ok2:
                return plain
    return fen


def grid_from_fen(fen: str):
    """parse the piece placement and side to move back out of a FEN."""
    try:
        parts = fen.split()
        placement, turn = parts[0], parts[1]
    except (IndexError, ValueError):
        return None, "?"
    rows = placement.split("/")
    if len(rows) != 8:
        return None, turn
    grid = [[None] * 8 for _ in range(8)]
    for r, row in enumerate(rows):
        c = 0
        for ch in row:
            if ch.isdigit():
                c += int(ch)
                continue
            if c > 7:
                return None, turn
            grid[r][c] = ch
            c += 1
        if c != 8:
            return None, turn
    return grid, turn


def fen_playable(fen: str) -> tuple[bool, str]:
    """validate the FEN that actually reaches the engine.

    checking the raw read was not enough: the doubt blockers are added after
    the read, and it was the blocked position that made Stockfish exit.
    """
    grid, turn = grid_from_fen(fen)
    if grid is None or turn not in ("w", "b"):
        return False, "unparseable fen"
    return position_playable(grid, turn)


def infer_ep(prev_grid, grid, turn_that_moved: str) -> str:
    """a double pawn push leaves an empty square behind it."""
    if prev_grid is None:
        return "-"
    pawn = "P" if turn_that_moved == "w" else "p"
    for r in range(8):
        for c in range(8):
            if grid[r][c] != pawn or prev_grid[r][c] == pawn:
                continue
            if turn_that_moved == "w" and r == 4 and prev_grid[6][c] == pawn:
                return f"{chr(97 + c)}3"
            if turn_that_moved == "b" and r == 3 and prev_grid[1][c] == pawn:
                return f"{chr(97 + c)}6"
    return "-"


def find_move(prev_grid, grid) -> tuple[str, str] | None:
    """return (from_square, to_square) in board coords, or None."""
    if prev_grid is None:
        return None
    lost: list[tuple[int, int, str]] = []
    gained: list[tuple[int, int, str]] = []
    for r in range(8):
        for c in range(8):
            a, b = prev_grid[r][c], grid[r][c]
            if a == b:
                continue
            if a:
                lost.append((r, c, a))
            if b:
                gained.append((r, c, b))
    if not lost or not gained:
        return None

    def sq(rc):
        r, c = rc
        return f"{chr(97 + c)}{8 - r}"

    best = None
    best_d = 1e9
    for lr, lc, lp in lost:
        for gr, gc, gp in gained:
            if lp.upper() != gp.upper():
                continue
            d = (lr - gr) ** 2 + (lc - gc) ** 2
            if d < best_d:
                best_d = d
                best = ((lr, lc), (gr, gc))
    if not best:
        # castling: king and rook both move; king's target is g/c on same rank
        for lr, lc, lp in lost:
            for gr, gc, gp in gained:
                if lp.upper() not in ("K", "R") or lr != gr:
                    continue
                if lp.upper() == "K" and gc in (2, 6) and lc == 4:
                    return sq((lr, lc)), sq((gr, gc))
                if lp.upper() == "R" and gc in (3, 5) and lc in (0, 7):
                    return sq((lr, lc)), sq((gr, gc))
        # fallback: promotion (pawn leaves, a piece appears on the last rank)
        for lr, lc, lp in lost:
            for gr, gc, gp in gained:
                if lp.upper() != "P":
                    continue
                if (lp == "P" and gr == 0 and lr == 1) or (
                    lp == "p" and gr == 7 and lr == 6
                ):
                    if abs(lc - gc) <= 1:
                        return sq((lr, lc)), sq((gr, gc))
        return None

    return sq(best[0]), sq(best[1])


def move_legal_on_grid(grid, fr: str, to: str, mover: str, ep: str = "-",
                       doubt=None) -> bool:
    """Is fr->to legal on the *visible* grid for side `mover`?

    This is a sanity gate, not a full chess ruleset: it checks piece color,
    basic movement shape, and that the path is not blocked. Used so we never
    draw or auto-click a move the board on screen cannot perform.

    `doubt` is an optional set of (row, col) squares the scanner could not
    classify. Such a square looks EMPTY in the grid, so a piece passing
    through it would be approved while on screen it goes straight through a
    piece. Any move whose path (or destination) touches a doubtful square is
    therefore rejected.
    """
    if grid is None or len(fr) < 2 or len(to) < 2:
        return False
    fr_r, fr_c = 8 - int(fr[1]), ord(fr[0]) - 97
    to_r, to_c = 8 - int(to[1]), ord(to[0]) - 97
    if not (0 <= fr_r < 8 and 0 <= fr_c < 8 and 0 <= to_r < 8 and 0 <= to_c < 8):
        return False
    piece = grid[fr_r][fr_c]
    if not piece:
        return False
    if piece.isupper() != (mover == "w"):
        return False
    doubt_set = set(doubt) if doubt else set()
    if (to_r, to_c) in doubt_set:
        return False
    target = grid[to_r][to_c]
    if target and target.isupper() == piece.isupper():
        return False
    dr, dc = to_r - fr_r, to_c - fr_c
    p = piece.upper()

    if p == "N":
        return sorted([abs(dr), abs(dc)]) == [1, 2]

    adr, adc = abs(dr), abs(dc)

    def path_clear():
        step_r = (dr > 0) - (dr < 0)
        step_c = (dc > 0) - (dc < 0)
        r, c = fr_r + step_r, fr_c + step_c
        while (r, c) != (to_r, to_c):
            if grid[r][c]:
                return False
            if (r, c) in doubt_set:
                return False
            r += step_r
            c += step_c
        return True

    if p == "R":
        if dr == 0 and dc != 0 or dc == 0 and dr != 0:
            return path_clear()
        return False

    if p == "B":
        if adr == adc and adr > 0:
            return path_clear()
        return False

    if p == "Q":
        if (dr == 0 and dc != 0) or (dc == 0 and dr != 0) or (adr == adc and adr > 0):
            return path_clear()
        return False

    if p == "K":
        if adc == 2 and dr == 0 and fr_c == 4:
            # castling: squares between king and rook empty, rook present
            rook_col = 7 if to_c == 6 else 0
            rook = "R" if piece.isupper() else "r"
            if grid[fr_r][rook_col] != rook:
                return False
            step = 1 if to_c == 6 else -1
            c = fr_c + step
            while c != to_c:
                if grid[fr_r][c]:
                    return False
                c += step
            return True
        return max(adr, adc) == 1

    if p == "P":
        if mover == "w":
            if dc == 0 and to_r == fr_r - 1 and not target:
                return True
            if dc == 0 and to_r == fr_r - 2 and fr_r == 6 and not target:
                return (not grid[fr_r - 1][fr_c] and not grid[fr_r - 2][fr_c]
                        and (fr_r - 1, fr_c) not in doubt_set)
            if adc == 1 and to_r == fr_r - 1:
                if target:
                    return True
                if ep != "-":
                    return to == ep
                return False
            return False
        else:
            if dc == 0 and to_r == fr_r + 1 and not target:
                return True
            if dc == 0 and to_r == fr_r + 2 and fr_r == 1 and not target:
                return (not grid[fr_r + 1][fr_c] and not grid[fr_r + 2][fr_c]
                        and (fr_r + 1, fr_c) not in doubt_set)
            if adc == 1 and to_r == fr_r + 1:
                if target:
                    return True
                if ep != "-":
                    return to == ep
                return False
            return False
    return False


# ---------------------------------------------------------------- overlay

class Overlay:
    def __init__(self, root: tk.Tk, rect, flipped: bool):
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-transparentcolor", TRANSPARENT)
        x, y, w, h = rect
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self.canvas = tk.Canvas(self.win, bg=TRANSPARENT, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.rect = rect
        self.flipped = flipped
        self.win.update_idletasks()
        self._click_through()
        self.exclude_from_capture()

    def _click_through(self) -> None:
        import ctypes
        from ctypes import wintypes
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetAncestor.restype = wintypes.HWND
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetWindowLongW.restype = ctypes.c_long
            user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.SetWindowLongW.restype = ctypes.c_long
            user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]

            hwnd = user32.GetAncestor(self.win.winfo_id(), 2)  # GA_ROOT
            if not hwnd:
                return
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_NOACTIVATE = 0x08000000
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        except Exception:
            pass

    def exclude_from_capture(self) -> None:
        """keep our own arrows out of screen grabs (win10 2004+)."""
        import ctypes
        from ctypes import wintypes
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetAncestor.restype = wintypes.HWND
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
            user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
            hwnd = user32.GetAncestor(self.win.winfo_id(), 2)
            WDA_EXCLUDEFROMCAPTURE = 0x00000011
            self.capture_excluded = bool(user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))
        except Exception:
            self.capture_excluded = False

    def resize(self, rect, flipped: bool) -> None:
        x, y, w, h = rect
        self.rect = rect
        self.flipped = flipped
        self.win.geometry(f"{w}x{h}+{x}+{y}")

    def clear(self) -> None:
        self.canvas.delete("all")

    def show(self) -> None:
        self.win.deiconify()
        self.win.attributes("-topmost", True)
        try:
            self.win.lift()
        except Exception:
            pass

    def hide(self) -> None:
        self.win.withdraw()

    def _xy(self, square: str) -> tuple[float, float]:
        f = ord(square[0]) - 97
        rank = int(square[1]) - 1
        row = 7 - rank
        if self.flipped:
            row = 7 - row
            f = 7 - f
        _, _, w, h = self.rect
        return (f + 0.5) * w / 8.0, (row + 0.5) * h / 8.0

    def draw(self, moves: list[str], highlight=None) -> None:
        self.clear()
        _, _, w, h = self.rect
        sq = min(w, h) / 8.0
        width = max(4, int(sq * 0.11))

        if highlight:
            for square, color in highlight:
                cx, cy = self._xy(square)
                self.canvas.create_rectangle(
                    cx - sq / 2, cy - sq / 2, cx + sq / 2, cy + sq / 2,
                    outline=color, width=max(2, width // 2),
                )

        for idx, uci in enumerate(moves):
            if not uci or len(uci) < 4:
                continue
            if not (uci[0] in "abcdefgh" and uci[1] in "12345678"):
                continue
            if not (uci[2] in "abcdefgh" and uci[3] in "12345678"):
                continue
            if uci[0:2] == uci[2:4]:
                continue
            x1, y1 = self._xy(uci[0:2])
            x2, y2 = self._xy(uci[2:4])
            dx, dy = x2 - x1, y2 - y1
            length = (dx * dx + dy * dy) ** 0.5 or 1.0
            x1 += dx / length * sq * 0.15
            y1 += dy / length * sq * 0.15
            x2 -= dx / length * sq * 0.22
            y2 -= dy / length * sq * 0.22
            color = ARROW_COLORS[idx % len(ARROW_COLORS)]
            self.canvas.create_line(
                x1, y1, x2, y2, fill=color,
                width=width if idx == 0 else max(2, width - 3),
                arrow=tk.LAST, arrowshape=(sq * 0.34, sq * 0.42, sq * 0.16),
                capstyle=tk.ROUND, joinstyle=tk.ROUND,
            )


# ---------------------------------------------------------------- calibration

class Calibrator:
    """drag a rectangle around the board on a dimmed full screen."""

    def __init__(self, root: tk.Tk, callback):
        self.callback = callback
        self.root = root
        vx, vy, vw, vh = vision.virtual_screen()
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", 0.30)
        self.win.geometry(f"{vw}x{vh}+{vx}+{vy}")
        self.win.configure(bg="#000000")
        self.canvas = tk.Canvas(self.win, bg="#000000", highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.create_text(
            vw // 2, 40, text="drag a box around the chess board  (esc to cancel)",
            fill="#9fd39f", font=("Consolas", 16, "bold"),
        )
        self.start = None
        self.rect_id = None
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.win.bind("<Escape>", lambda _e: self._cancel())
        self.win.focus_force()

    def _press(self, e):
        self.start = (e.x_root, e.y_root)
        if self.rect_id:
            self.canvas.delete(self.rect_id)
        vx, vy, _, _ = vision.virtual_screen()
        self.rect_id = self.canvas.create_rectangle(
            e.x_root - vx, e.y_root - vy, e.x_root - vx, e.y_root - vy,
            outline="#9fd39f", width=3,
        )

    def _drag(self, e):
        if not self.start or not self.rect_id:
            return
        vx, vy, _, _ = vision.virtual_screen()
        self.canvas.coords(
            self.rect_id,
            self.start[0] - vx, self.start[1] - vy,
            e.x_root - vx, e.y_root - vy,
        )

    def _release(self, e):
        if not self.start:
            return
        x1, y1 = self.start
        x2, y2 = e.x_root, e.y_root
        x, y = min(x1, x2), min(y1, y2)
        w, h = abs(x2 - x1), abs(y2 - y1)
        self.win.destroy()
        if w < 120 or h < 120:
            self.callback(None)
            return
        side = min(w, h)
        self.callback((x, y, side, side))

    def _cancel(self):
        self.win.destroy()
        self.callback(None)


# ---------------------------------------------------------------- app

class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("mango chess overlay")
        root.geometry("390x480+40+40")
        root.configure(bg="#171714")
        root.attributes("-topmost", True)

        self.cfg = {**DEFAULT_CONFIG, **(vision.load_json(CONFIG_PATH, {}) or {})}
        debuglog.set_enabled(bool(self.cfg.get("logging", True)))
        debuglog.prune()
        debuglog.event("app_start", logging=self.cfg.get("logging", True))
        self.templates = vision.load_json(TEMPLATES_PATH, None)
        self.engine: UciEngine | None = None
        self.engine_ready = False
        self.searching = False
        self.pending_fen: str | None = None
        self.lines: dict[int, dict] = {}

        self.prev_grid = None
        self.grid = None
        self.turn = "w"
        self.castling = "KQkq"
        self.half = 0
        self.full = 1
        self._ep = "-"
        self.last_fen = ""
        self.last_uci: str | None = None
        self.last_move: tuple[str, str] | None = None
        self.running = False
        self.msg_queue: queue.Queue[tuple[int, str]] = queue.Queue()
        self._engine_gen = 0
        self._restart_scheduled = False
        self.overlay: Overlay | None = None
        self.last_auto_uci = ""
        self.last_auto_ts = 0.0
        self.candidate_grid = None
        self.candidate_count = 0
        self._last_depth = 0
        self._warned_fen = ""
        self._last_activity = time.monotonic()
        self._last_unknown = 0
        self._expect_change_at = 0.0
        self._unclean_streak = 0
        self._restart_count = 0
        self._last_engine_restart = 0.0
        self._last_min_margin = 1.0
        self._last_arrows_ts = 0.0
        self._prev_drawn = None
        self._bad_streak = 0
        self._align_misses = 0
        self._needs_align = False
        self._doubt = set()
        self._last_drift_check = 0.0
        self.humanizer = Humanizer(int(self.cfg.get("human_rating", 1800)))
        # the humanized move is decided once per position and then waited out:
        # deciding again on every poll would re-roll the pick and click
        # whatever came due first. fen-keyed so a changed position re-decides.
        self._pending_play: dict | None = None
        self._pending_fen = ""

        self._build_ui()
        self.root.after(120, self._drain)
        self.root.after(120, self._maybe_start)

    # ---- ui

    def _build_ui(self) -> None:
        bg, panel, fg = "#171714", "#1d1d19", "#eceae5"
        muted, accent, border = "#999999", "#9fd39f", "#34342f"
        mono = tkfont.Font(family="Consolas", size=9)
        mono_b = tkfont.Font(family="Consolas", size=10, weight="bold")

        head = tk.Frame(self.root, bg=panel, highlightbackground=border, highlightthickness=1)
        head.pack(fill="x", padx=8, pady=(8, 6))
        tk.Label(head, text="mango chess overlay", bg=panel, fg=accent, font=mono_b).pack(side="left", padx=10, pady=7)
        self.lbl_state = tk.Label(head, text="idle", bg=panel, fg=muted, font=mono)
        self.lbl_state.pack(side="right", padx=10)

        self.lbl_eval = tk.Label(self.root, text="--", bg=bg, fg=fg,
                                 font=tkfont.Font(family="Consolas", size=22, weight="bold"))
        self.lbl_eval.pack(pady=(2, 0))
        self.lbl_best = tk.Label(self.root, text="best: --", bg=bg, fg=accent, font=mono_b)
        self.lbl_best.pack()
        self.lbl_meta = tk.Label(self.root, text="calibrate the board, then learn pieces",
                                 bg=bg, fg=muted, font=mono, wraplength=330, justify="center")
        self.lbl_meta.pack(pady=(2, 6))

        self.lines_box = tk.Text(self.root, height=6, bg="#1b1b18", fg="#cfcfc7", relief="flat",
                                 font=mono, wrap="word", padx=8, pady=6,
                                 highlightbackground=border, highlightthickness=1)
        self.lines_box.pack(fill="x", padx=8)
        self.lines_box.configure(state="disabled")

        eng = tk.Frame(self.root, bg=bg)
        eng.pack(fill="x", padx=8, pady=(6, 0))
        self.entry_engine = tk.Entry(eng, bg="#111110", fg=fg, insertbackground=fg,
                                     relief="flat", font=mono, highlightbackground=border,
                                     highlightthickness=1)
        self.entry_engine.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 5))
        self.entry_engine.insert(0, self.cfg.get("engine_path", ""))
        tk.Button(eng, text="...", command=self._pick_engine, bg="#23231f", fg=fg,
                  relief="flat", font=mono, width=3).pack(side="left", padx=(0, 5))
        tk.Button(eng, text="start", command=self._start_engine, bg="#263326", fg="#dff0df",
                  relief="flat", font=mono, width=6).pack(side="left")

        row1 = tk.Frame(self.root, bg=bg)
        row1.pack(fill="x", padx=8, pady=(6, 0))
        tk.Button(row1, text="calibrate", command=self._calibrate, bg="#23231f", fg=fg,
                  relief="flat", font=mono).pack(side="left", expand=True, fill="x", padx=(0, 4))
        tk.Button(row1, text="auto", command=self._autocalibrate, bg="#23231f", fg=fg,
                  relief="flat", font=mono).pack(side="left", expand=True, fill="x", padx=(0, 4))
        tk.Button(row1, text="learn pieces", command=self._learn, bg="#23231f", fg=fg,
                  relief="flat", font=mono).pack(side="left", expand=True, fill="x", padx=(0, 4))
        tk.Button(row1, text="scan once", command=self._scan_once, bg="#23231f", fg=fg,
                  relief="flat", font=mono).pack(side="left", expand=True, fill="x")

        row2 = tk.Frame(self.root, bg=bg)
        row2.pack(fill="x", padx=8, pady=(5, 0))
        self.btn_live = tk.Button(row2, text="start live", command=self._toggle_live,
                                  bg="#263326", fg="#dff0df", relief="flat", font=mono)
        self.btn_live.pack(side="left", expand=True, fill="x", padx=(0, 4))
        tk.Button(row2, text="reset position", command=self._reset, bg="#23231f", fg=fg,
                  relief="flat", font=mono).pack(side="left", expand=True, fill="x", padx=(0, 4))
        tk.Button(row2, text="log", command=self._open_log, bg="#23231f", fg=fg,
                  relief="flat", font=mono).pack(side="left", expand=True, fill="x")

        row3 = tk.Frame(self.root, bg=bg)
        row3.pack(fill="x", padx=8, pady=(5, 0))
        self.var_flip = tk.BooleanVar(value=bool(self.cfg.get("flipped")))
        self.var_arrows = tk.BooleanVar(value=bool(self.cfg.get("show_arrows", True)))
        self.var_myturn = tk.BooleanVar(value=bool(self.cfg.get("only_my_turn", True)))
        self.var_auto = tk.BooleanVar(value=bool(self.cfg.get("auto_move", False)))
        self.var_myside = tk.StringVar(value=self.cfg.get("my_color", "w"))
        tk.Checkbutton(row3, text="flipped", variable=self.var_flip, command=self._on_flip,
                       bg=bg, fg=fg, selectcolor="#23231f", activebackground=bg,
                       activeforeground=fg, font=mono, bd=0, highlightthickness=0
                       ).pack(side="left")
        tk.Checkbutton(row3, text="arrows", variable=self.var_arrows, command=self._save_cfg,
                       bg=bg, fg=fg, selectcolor="#23231f", activebackground=bg,
                       activeforeground=fg, font=mono, bd=0, highlightthickness=0
                       ).pack(side="left", padx=(6, 0))
        tk.Checkbutton(row3, text="my turn", variable=self.var_myturn, command=self._save_cfg,
                       bg=bg, fg=fg, selectcolor="#23231f", activebackground=bg,
                       activeforeground=fg, font=mono, bd=0, highlightthickness=0
                       ).pack(side="left", padx=(6, 0))
        tk.Checkbutton(row3, text="auto", variable=self.var_auto, command=self._save_cfg,
                       bg=bg, fg=fg, selectcolor="#23231f", activebackground=bg,
                       activeforeground=fg, font=mono, bd=0, highlightthickness=0
                       ).pack(side="left", padx=(6, 0))
        tk.OptionMenu(row3, self.var_myside, "w", "b", command=lambda _: self._on_myside()).pack(side="left", padx=(4, 0))
        self.var_depth = tk.StringVar(value=str(self.cfg.get("depth", 14)))
        tk.Label(row3, text="depth", bg=bg, fg=muted, font=mono).pack(side="left", padx=(8, 2))
        tk.OptionMenu(row3, self.var_depth, "10", "12", "14", "16", "18", "20",
                      command=lambda _: self._on_depth()).pack(side="left")

        row4 = tk.Frame(self.root, bg=bg)
        row4.pack(fill="x", padx=8, pady=(5, 8))
        self.var_human = tk.BooleanVar(value=bool(self.cfg.get("humanize", False)))
        self.var_rating = tk.StringVar(value=str(self.cfg.get("human_rating", 1800)))
        tk.Checkbutton(row4, text="human", variable=self.var_human, command=self._on_human,
                       bg=bg, fg=fg, selectcolor="#23231f", activebackground=bg,
                       activeforeground=fg, font=mono, bd=0, highlightthickness=0
                       ).pack(side="left")
        tk.Label(row4, text="rating", bg=bg, fg=muted, font=mono).pack(side="left", padx=(8, 2))
        tk.OptionMenu(row4, self.var_rating, "1200", "1500", "1800", "2000", "2200", "2400",
                      command=lambda _: self._on_human()).pack(side="left")
        self.lbl_human = tk.Label(row4, text="", bg=bg, fg=muted, font=mono)
        self.lbl_human.pack(side="left", padx=(8, 0))

    # ---- config

    def _save_cfg(self) -> None:
        self.cfg["flipped"] = bool(self.var_flip.get())
        self.cfg["show_arrows"] = bool(self.var_arrows.get())
        self.cfg["only_my_turn"] = bool(self.var_myturn.get())
        self.cfg["auto_move"] = bool(self.var_auto.get())
        self.cfg["my_color"] = self.var_myside.get() if self.var_myside.get() in ("w", "b") else "w"
        self.cfg["engine_path"] = self.entry_engine.get().strip()
        if hasattr(self, "var_human"):
            self.cfg["humanize"] = bool(self.var_human.get())
            self.cfg["human_rating"] = self._rating()
        vision.save_json(CONFIG_PATH, self.cfg)

    def _rating(self) -> int:
        try:
            return int(self.var_rating.get())
        except (ValueError, AttributeError):
            return 1800

    def _on_human(self) -> None:
        """humanize toggle / rating change.

        a new rating is a new humanizer: tilt and loss history belong to the
        old one and carrying them over would start the new rating tilted.
        """
        self.humanizer = Humanizer(self._rating())
        self._pending_play = None
        self._pending_fen = ""
        self._save_cfg()
        on = bool(self.var_human.get())
        self._update_meta()
        self._state(f"human {self._rating()}" if on else "human off")
        debuglog.event("humanize_set", enabled=on, rating=self._rating())
        if self.running and self.last_fen and on:
            # the candidate pool has to grow for the picker to have anything
            # worse to choose from; re-analyze at the wider MultiPV now.
            self._analyze_current()

    def _humanize_on(self) -> bool:
        return bool(self.cfg.get("humanize", False))

    def _open_log(self) -> None:
        try:
            os.startfile(os.path.dirname(debuglog.log_path()))
        except Exception as exc:
            self._state(f"log: {exc}")

    def _on_depth(self) -> None:
        try:
            d = int(self.var_depth.get())
        except ValueError:
            return
        self.cfg["depth"] = d
        self._save_cfg()
        if self.running and self.last_fen:
            self._analyze_current()

    def _on_flip(self) -> None:
        self._save_cfg()
        if self.overlay and self.cfg.get("board_rect"):
            self.overlay.resize(tuple(self.cfg["board_rect"]), self.cfg["flipped"])
            self._redraw()

    def _on_myside(self) -> None:
        """picking your side also picks the board orientation.

        chess.com always shows your own pieces at the bottom, so playing black
        means the board is flipped. keeping these two settings independent is
        what made the app wait for the opponent's turn when playing black: the
        side was "b" but `flipped` was still false, so the read came out mirrored
        and the turn never matched.
        """
        self._save_cfg()
        side = self.var_myside.get()
        want = side == "b"
        if bool(self.cfg.get("flipped")) != want:
            self.cfg["flipped"] = want
            self.var_flip.set(want)
            self._save_cfg()
            if self.overlay and self.cfg.get("board_rect"):
                self.overlay.resize(tuple(self.cfg["board_rect"]), want)
        # a side change invalidates the tracked board: the next read starts clean
        self.prev_grid = None
        self.grid = None
        self.candidate_grid = None
        self.candidate_count = 0
        self.turn = side if side in ("w", "b") else "w"
        self._ep = "-"
        self.last_fen = ""
        self.last_uci = None
        self._clear_pending_play()
        self.lines.clear()
        if self.overlay:
            self.overlay.clear()
        self._state(f"playing {side} — flipped={want}")
        debuglog.event("side_changed", my_color=side, flipped=want)
        self._redraw()

    def _pick_engine(self) -> None:
        path = filedialog.askopenfilename(
            title="select stockfish executable",
            filetypes=[("executables", "*.exe"), ("all files", "*.*")],
        )
        if path:
            self.entry_engine.delete(0, "end")
            self.entry_engine.insert(0, path)
            self._save_cfg()

    # ---- engine

    def _start_engine(self, force: bool = False) -> None:
        self._restart_scheduled = False
        path = self.entry_engine.get().strip().strip('"')
        if not path or not os.path.isfile(path):
            self._state("engine path invalid")
            return
        # never spawn a second process while the current one is healthy: the
        # watchdog and the exit handler both want to restart, and without this
        # guard each one created an engine, then the other one replaced it.
        if self.engine and self.engine.alive() and self.engine_ready and not force:
            return
        if self.engine:
            old = self.engine
            self.engine = None
            old.quit()
        self.engine_ready = False
        self.searching = False
        self.pending_fen = None
        self._state("starting engine")
        debuglog.event("engine_start", path=path)
        self._engine_gen += 1
        try:
            self.engine = UciEngine(path, self.msg_queue.put, gen=self._engine_gen)
            self.engine.start()
        except Exception as exc:
            self._state(f"engine failed: {exc}")
            debuglog.event("engine_start_failed", error=str(exc))
            self.engine = None

    def _drain(self) -> None:
        try:
            while True:
                gen, line = self.msg_queue.get_nowait()
                self._on_engine_line(gen, line)
        except queue.Empty:
            pass
        self.root.after(120, self._drain)

    def _on_engine_line(self, gen: int, line: str) -> None:
        # messages from a replaced engine describe a process nobody owns any
        # more. acting on them is what produced two engines respawning each
        # other forever (32 starts in one session).
        if gen != self._engine_gen:
            return
        if line == "__exit__":
            self.engine_ready = False
            self.searching = False
            self._state("engine exited")
            debuglog.event("engine_exit", restart_count=self._restart_count)
            # Restart forever while live, with backoff. The old hard cap of 2
            # attempts meant a game that lasted longer than two engine crashes
            # silently lost its engine and stopped suggesting moves — exactly
            # what the user reported after 3 moves.
            if self.running and not self._restart_scheduled:
                self._restart_scheduled = True
                self._restart_count += 1
                delay = min(8000, 1200 * self._restart_count)
                self.root.after(delay, self._start_engine)
                self._state(f"engine exited — restarting ({self._restart_count})")
            return
        if line.startswith("__error__ "):
            self._state("engine: " + line[10:][:60])
            debuglog.event("engine_error", error=line[10:][:200])
            return
        if line == "uciok":
            self.engine.send("setoption name Threads value 2")
            self.engine.send("setoption name Hash value 128")
            self.engine.send("isready")
            return
        if line == "readyok":
            self.engine_ready = True
            self.engine.send("ucinewgame")
            self._state("engine ready")
            debuglog.event("engine_ready")
            # a healthy engine clears the backoff so one old crash does not
            # slow down a later restart.
            if self._restart_count:
                debuglog.event("engine_restart_ok", attempts=self._restart_count)
            self._restart_count = 0
            self._restart_scheduled = False
            if self.running:
                self._analyze_current()
            return
        if line.startswith("info "):
            if self.pending_fen:
                # these lines belong to the search we just stopped — they
                # describe the old position and must not be rendered.
                debuglog.event("info_stale_dropped")
                return
            info = parse_info(line)
            if not info["pv"] or not info["score"] or not self.searching:
                return
            self._last_activity = time.monotonic()
            self.lines[info["multipv"]] = info
            self._render_lines()
            return
        if line.startswith("bestmove "):
            parts = line.split()
            best = parts[1] if len(parts) > 1 and parts[1] != "(none)" else None
            self.searching = False
            self._last_activity = time.monotonic()
            if self.pending_fen:
                fen = self.pending_fen
                self.pending_fen = None
                self._request(fen)
                return
            if best:
                self.last_uci = best
            debuglog.event("engine_bestmove", uci=best or None)
            self._render_lines()
            self._state("ready")

    def _request(self, fen: str) -> None:
        if not self.engine or not self.engine_ready:
            return
        # never hand Stockfish a position it will abort on: an impossible FEN
        # makes it exit with code 1 and take the whole overlay down with it.
        # validate the fen that is actually sent — the doubt blockers are added
        # after the read, and it was the blocked position that killed the engine.
        ok, why = fen_playable(fen)
        if not ok:
            self.lines.clear()
            self.last_uci = None
            if self.overlay:
                self.overlay.clear()
            self._state(f"board unreadable ({why}) — press learn pieces")
            debuglog.event("fen_rejected", reason=why, fen=fen)
            return
        self.lines.clear()
        if self.searching:
            self.pending_fen = fen
            self.engine.stop()
            debuglog.event("analyze_queued", fen=fen)
            return
        self.searching = True
        depth = int(self.cfg.get("depth", 14))
        multipv = self._search_multipv()
        debuglog.event("analyze_start", fen=fen, depth=depth, multipv=multipv)
        self.engine.analyze(fen, depth, multipv)

    def _search_multipv(self) -> int:
        """MultiPV to send to the engine.

        the panel shows `multipv` lines either way. when humanizing, the
        picker needs a deeper pool of alternatives to choose from, so the
        engine search is widened without changing what the panel displays.
        """
        shown = int(self.cfg.get("multipv", 2))
        if self._humanize_on():
            return max(shown, HUMAN_MIN_MULTIPV)
        return shown

    def _analyze_current(self) -> None:
        if not self.last_fen:
            return
        self._request(self.last_fen)

    # ---- vision

    def _calibrate(self) -> None:
        self._state("drag the board")
        Calibrator(self.root, self._on_calibrated)

    def _autocalibrate(self) -> None:
        """find the board by itself, no dragging."""
        self._state("looking for the board")
        self.root.update_idletasks()
        vx, vy, vw, vh = vision.virtual_screen()
        gx = max(vx, 0)
        gy = max(vy, 0)
        gw = min(vw, vx + vw) - gx
        gh = min(vh, vy + vh) - gy
        # a single grab can catch the page mid-reflow (an ad loading resizes the
        # board); retry on fresh captures before giving up.
        found = vision.autocalibrate_live(
            lambda: vision.grab((gx, gy, gw, gh)), gw, gh)
        if not found:
            self._state("no board found — open the board and retry")
            debuglog.event("autocalibrate_failed", w=gw, h=gh)
            return
        bx, by, side = found
        rect = (int(round(bx)) + gx, int(round(by)) + gy, int(round(side)),
                int(round(side)))
        self._on_calibrated(rect)
        debuglog.event("autocalibrate", rect=list(rect))
        self._state(f"auto board {rect[2]}x{rect[3]} at {rect[0]},{rect[1]}")

    def _on_calibrated(self, rect) -> None:
        if not rect:
            self._state("calibration cancelled")
            return
        self.cfg["board_rect"] = list(rect)
        self._save_cfg()
        if self.overlay:
            self.overlay.resize(rect, self.cfg["flipped"])
        else:
            self.overlay = Overlay(self.root, rect, self.cfg["flipped"])
            self.overlay.hide()
        self._state(f"board {rect[2]}x{rect[3]}")
        debuglog.event("calibrate", rect=list(rect))
        self._align_misses = 0
        self._bad_streak = 0
        # a hand-drawn box is usually a few percent off; align on the very first
        # capture so the first scan is accurate instead of failing 3 times first.
        self._needs_align = True

    def _capture_board(self, refine: bool = False):
        rect = self.cfg.get("board_rect")
        if not rect:
            self._state("calibrate first")
            return None
        auto = bool(self.cfg.get("auto_align", True))
        x, y, w, h = rect
        if auto:
            # grab a padded area so the board can be re-located inside it even
            # when the user's drag was a bit small or offset (the reported case
            # was ~8% too large, so 12% of slack is needed).
            pad = max(12, int(w * 0.12))
            grab_rect = (x - pad, y - pad, w + 2 * pad, h + 2 * pad)
            # never grab outside the virtual desktop: BitBlt returns garbage
            # (or fails) past the edge and the board would look missing.
            vx, vy, vw, vh = vision.virtual_screen()
            gx = max(vx, grab_rect[0])
            gy = max(vy, grab_rect[1])
            gw = min(grab_rect[0] + grab_rect[2], vx + vw) - gx
            gh = min(grab_rect[1] + grab_rect[3], vy + vh) - gy
            if gw < 64 or gh < 64:
                self._state("board is off screen — recalibrate")
                return None
            grab_rect = (gx, gy, gw, gh)
        else:
            grab_rect = (x, y, w, h)

        hidden = False
        if self.overlay and not getattr(self.overlay, "capture_excluded", False):
            self.overlay.hide()
            hidden = True
            time.sleep(0.05)
        try:
            data, stride = vision.grab(grab_rect)
        except Exception as exc:
            self._state(f"capture failed: {exc}")
            if hidden and self.overlay:
                self.overlay.show()
            return None

        if auto and (refine or self._needs_align):
            # Align ONLY on an explicit request (calibrate / learn). It used to
            # also run after 3 bad reads, and that was catastrophic: a piece
            # animation produces bad reads, the edge detector then runs over a
            # board full of pieces/highlights, returns garbage, and the rect
            # walks off the board permanently (seen in the log: it drifted from
            # [227,148] to [358,14] and never recovered).
            #
            # The locator is now the nine-line grid signature: a board uniquely
            # has nine evenly spaced lines running edge to edge, so a rect
            # shifted by a fraction of a square is rejected outright. That is
            # what makes an automatic alignment safe at all — the old
            # checkerboard score was periodic and happily accepted a rect that
            # was a third of a square off, which is exactly the ~9% stretch that
            # made whole ranks read as empty.
            self._needs_align = False
            found = vision.autocalibrate(data, stride, grab_rect[2], grab_rect[3])
            if not found:
                # the page may still have been settling when this frame was
                # captured (an ad finishing its load resizes the board). one
                # more grab costs ~45 ms and avoids a bogus "not found".
                try:
                    data2, stride2 = vision.grab(grab_rect)
                    found = vision.autocalibrate(data2, stride2,
                                                 grab_rect[2], grab_rect[3])
                    if found:
                        data, stride = data2, stride2
                except Exception:
                    pass
            if found:
                fx, fy, fside = found
                # autocalibrate reports buffer coords; the app talks screen coords
                rx = int(round(fx)) + grab_rect[0]
                ry = int(round(fy)) + grab_rect[1]
                rs = int(round(fside))
                # sanity: a real misalignment is a few percent. anything bigger
                # is a bad detection and would destroy a good rect.
                max_shift = max(14.0, w * 0.10)
                if (abs(rx - x) <= max_shift and abs(ry - y) <= max_shift
                        and abs(rs - w) <= max_shift):
                    if (rx, ry, rs) != (x, y, w):
                        debuglog.event("auto_align", before=[x, y, w],
                                       after=[rx, ry, rs])
                        self.cfg["board_rect"] = [rx, ry, rs, rs]
                        vision.save_json(CONFIG_PATH, self.cfg)
                        x, y, w, h = rx, ry, rs, rs
                        if self.overlay:
                            self.overlay.resize((x, y, w, h),
                                                bool(self.cfg.get("flipped")))
                else:
                    debuglog.event("auto_align_rejected",
                                   before=[x, y, w], proposed=[rx, ry, rs])
            else:
                debuglog.event("auto_align_not_found", hint=[x, y, w])

        if auto:
            # clamp the board box into the captured buffer: the grab area is
            # padded, so the board origin is an offset inside the buffer.
            ax, ay, aw, ah = grab_rect
            bw = min(int(w), aw)
            bh = min(int(h), ah)
            bx = max(0, min(int(x - ax), aw - bw))
            by = max(0, min(int(y - ay), ah - bh))
            if hidden and self.overlay:
                self.overlay.show()
            return data, stride, (bx, by, bw, bh)

        if hidden and self.overlay:
            self.overlay.show()
        # the grab starts at the rect origin, so the board sits at buffer (0,0)
        return data, stride, (0, 0, int(w), int(h))

    def _learn(self) -> None:
        cap = self._capture_board(refine=True)
        if not cap:
            return
        data, stride, rect = cap
        if len(rect) != 4:
            return
        self._state("learning pieces")
        self.root.update_idletasks()

        REQUIRED = {
            "wK", "wQ", "wR", "wB", "wN", "wP",
            "bK", "bQ", "bR", "bB", "bN", "bP",
        }
        best_tpl, best_flip, best_unknown = None, False, 99
        best_instances = {}
        best_missing = []
        best_side = None
        best_rank = None
        fail_reason = "no_templates"
        for flipped in (False, True):
            lstats: dict = {}
            tpl = vision.learn_templates(data, stride, rect, flipped, stats=lstats)
            if len(tpl) < 8:
                if not tpl:
                    fail_reason = "empty_capture"
                else:
                    fail_reason = f"too_few_types ({len(tpl)}/{len(REQUIRED)})"
                continue
            missing = sorted(REQUIRED - set(tpl))
            grid, unknown = vision.read_grid(data, stride, rect, tpl, flipped)
            if not vision.grid_ok(grid):
                fail_reason = "invalid_grid"
                continue
            # a mirrored start position is still "ok", so grid_ok cannot pick
            # the orientation. the side sitting at the bottom of the board does:
            # with black, chess.com flips the board and this was the whole bug.
            side = vision.start_position_side(grid)
            # rank candidates: a real start position first (side is not None),
            # then the standard orientation (white at the bottom), then the
            # cleanest read. without this, a mirrored board and an empty board
            # both "win" on equal unknown counts.
            rank = (
                1 if side is not None else 0,
                1 if side == "w" else 0,
                -unknown,
                len(tpl),
            )
            if best_rank is None or rank > best_rank:
                best_rank = rank
                best_tpl, best_flip, best_unknown = tpl, flipped, unknown
                best_instances = lstats.get("instances", {})
                best_missing = missing
                best_side = side

        if not best_tpl:
            self._state("learn failed: board must show the start position")
            if fail_reason == "empty_capture":
                msg = (
                    "The board doesn't look like a chess board.\n\n"
                    "Capture came back empty. Check that the calibrated box "
                    "covers the board and try again."
                )
            else:
                msg = (
                    "Learning needs the standard starting position on screen.\n\n"
                    "Your board does NOT appear to be at move 0 (a fresh game "
                    "or an analysis board). Some piece types could not be "
                    "found, so templates were not saved.\n\n"
                    "1. Open a NEW game (or analysis board at move 0)\n"
                    "2. Re-calibrate the board\n"
                    "3. Press 'learn pieces' again"
                )
            messagebox.showwarning("mango", msg)
            debuglog.event("learn_failed", reason=fail_reason,
                           missing=best_missing)
            return

        if best_missing:
            missing_txt = ", ".join(best_missing)
            self._state(f"learn failed: missing {len(best_missing)} piece types")
            debuglog.event("learn_failed", reason="missing_piece_types",
                           missing=best_missing)
            messagebox.showwarning(
                "mango",
                f"Could not identify all piece types ({missing_txt}).\n\n"
                "The board theme/contrast is probably confusing the scanner. "
                "Open a fresh game at move 0 on the standard 2D theme and "
                "press 'learn pieces' again.",
            )
            return

        self.templates = best_tpl
        vision.save_json(TEMPLATES_PATH, best_tpl)
        self.cfg["flipped"] = best_flip
        self.var_flip.set(best_flip)
        # the board being shown from black's side means the human is black:
        # chess.com flips the board for the black player. leaving my_color on
        # "w" made the app wait for the opponent's turn for the whole game.
        my_side = "b" if best_flip else "w"
        self.cfg["my_color"] = my_side
        self.var_myside.set(my_side)
        self._save_cfg()
        if self.overlay:
            br = self.cfg.get("board_rect")
            if br:
                self.overlay.resize(tuple(br), best_flip)
        self._state(f"learned {len(best_tpl)} pieces, flipped={best_flip}, you={my_side}")
        debuglog.event("learn", templates=len(best_tpl), flipped=best_flip,
                       my_color=my_side, side=best_side,
                       unknown=best_unknown, instances=best_instances)

        self.prev_grid = None
        self.grid = None
        self.turn = "w"
        self.castling = "KQkq"
        self.half, self.full = 0, 1
        self.last_move = None
        self._ep = "-"
        self._read_once()

    def _scan_once(self) -> None:
        try:
            self._read_once()
        except Exception as exc:
            self._state(f"scan error: {exc}")
            debuglog.event("scan_error", error=str(exc))

    def _read_once(self) -> None:
        if not self.templates:
            self._state("learn pieces first")
            return
        cap = self._capture_board()
        if not cap:
            return
        data, stride, rect = cap
        if len(rect) != 4:
            return
        flipped = bool(self.cfg.get("flipped"))
        stats: dict = {}
        grid, unknown = vision.read_grid(data, stride, rect, self.templates, flipped,
                                         prev=self.grid, stats=stats)
        self._last_unknown = unknown
        self._doubt = set(stats.get("doubt") or ())
        placement = vision.grid_to_placement(grid)

        squares = stats.get("squares") or []
        if squares:
            self._last_min_margin = min(sq["margin"] for sq in squares)
            if debuglog.enabled() and (unknown > 0 or self._last_min_margin < 0.10):
                weak = sum(1 for sq in squares if sq["margin"] < 0.10)
                debuglog.event("read_summary", unknown=unknown,
                               min_margin=round(self._last_min_margin, 3),
                               weak=weak)
        # orientation check runs BEFORE the ok/invalid gate, because a mirrored
        # start position is still a *legal* board and grid_ok cannot see it.
        # A correctly oriented start position always has white on rows 6-7, so
        # `side` must be "w"; "b" means the read is mirrored, whichever way the
        # stored `flipped` points. With black, chess.com flips the board, and a
        # stale setting made the app read the opponent's white pieces as its own
        # and wait for the wrong turn for the whole game.
        side = vision.start_position_side(grid)
        if side == "b":
            new_flip = not flipped
            alt_grid, alt_unknown = vision.read_grid(
                data, stride, rect, self.templates, new_flip,
                prev=None, stats=stats)
            if vision.start_position_side(alt_grid) == "w":
                grid, unknown = alt_grid, alt_unknown
                self._last_unknown = unknown
                self._doubt = set(stats.get("doubt") or ())
                placement = vision.grid_to_placement(grid)
                self.cfg["flipped"] = new_flip
                if hasattr(self, "var_flip"):
                    self.var_flip.set(new_flip)
                self._save_cfg()
                if self.overlay:
                    self.overlay.resize(rect, new_flip)
                debuglog.event("orientation_fixed", flipped=new_flip,
                               unknown=unknown)
                self._state(
                    f"board was mirrored — reading flipped={new_flip}"
                )

        if not vision.grid_ok(grid):
            # a transient misread must not wipe the current analysis/arrows:
            # only reset the debounce candidate and report. the committed grid
            # and engine lines stay until the next clean read overwrites them.
            self._bad_streak += 1
            self.candidate_grid = None
            self.candidate_count = 0
            self._update_meta()
            debuglog.event("bad_read", unknown=unknown, placement=placement,
                           streak=self._bad_streak)
            if self._bad_streak >= 25:
                self._bad_streak = 0
                self._state(
                    f"board doesn't match learned pieces ({unknown} unk) — "
                    "press 'learn pieces' with the board at START"
                )
                debuglog.event("chronic_bad_read", unknown=unknown)
            else:
                self._state(f"bad read ({unknown} unknown) — keep still")
            return

        self._bad_streak = 0
        # a board with many unreadable squares must not be analyzed: the FEN
        # would be full of blocker pieces and the engine would return nothing,
        # so the arrows would silently stop. better to say why.
        if unknown > 12:
            self._state(f"board unclear ({unknown} unk) — press learn pieces")
            if self.overlay:
                self.overlay.clear()
            debuglog.event("too_many_unknown", unknown=unknown)
            return
        prev_placement = (
            vision.grid_to_placement(self.grid) if self.grid is not None else None
        )
        # a board change with unclassified squares is not trustworthy: a piece
        # may be missing (engine would suggest moves through it) or a ghost may
        # be present. refuse to commit until the read is clean.
        if prev_placement is not None and placement != prev_placement and unknown > 4:
            self._unclean_streak += 1
            # escape hatch: never freeze on a permanently-noisy square; after
            # ~8 consecutive unclean polls, force-commit (resync) anyway.
            if self._unclean_streak >= 8:
                self._unclean_streak = 0
                self.candidate_grid = None
                self.candidate_count = 0
                self._state("unclean too long — forcing resync")
                debuglog.event("resync_forced", unknown=unknown, streak=8)
                self._resync(grid)
                return
            self._state(f"unclean read ({unknown} unknown) — waiting")
            self.candidate_grid = None
            self.candidate_count = 0
            self._update_meta()
            debuglog.event("unclean_wait", unknown=unknown, streak=self._unclean_streak)
            return
        self._unclean_streak = 0
        if self.grid is not None and placement == prev_placement:
            # steady state: same board as last committed one
            self.candidate_grid = None
            self.candidate_count = 0
            self._update_meta()
            fen = build_fen(grid, self.turn, self.castling, getattr(self, "_ep", "-"),
                            self.half, self.full, self._doubt)
            if fen != self.last_fen:
                self.last_fen = fen
                self.last_uci = None
                self.lines.clear()
                self._warned_fen = ""
                if self.overlay:
                    self.overlay.clear()
                self._analyze_current()
            self._redraw()
            return

        # board changed -> require 2 consecutive identical reads before committing
        if self.candidate_grid is None:
            self.candidate_grid = grid
            self.candidate_count = 1
            self._update_meta()
            return
        if vision.grid_to_placement(self.candidate_grid) == placement:
            self.candidate_count += 1
            if self.candidate_count < 2:
                return
        else:
            self.candidate_grid = grid
            self.candidate_count = 1
            self._update_meta()
            return

        # commit the change
        self.candidate_grid = None
        self.candidate_count = 0
        self._update_meta()

        move = find_move(self.grid, grid) if self.grid is not None else None
        if self.grid is not None and not move:
            self._resync(grid)
            return

        if move:
            prev = self.grid
            mover = self.turn
            self.last_move = move
            self.turn = "b" if mover == "w" else "w"
            self.castling = vision.update_castling(self.castling, grid)
            self._ep = infer_ep(prev, grid, mover)

            fr = 8 - int(move[0][1])
            fc = ord(move[0][0]) - 97
            tr = 8 - int(move[1][1])
            tc = ord(move[1][0]) - 97
            moving_piece = prev[fr][fc] if prev[fr][fc] else grid[tr][tc]
            is_pawn = bool(moving_piece) and moving_piece.upper() == "P"
            is_capture = prev[tr][tc] is not None
            is_double_push = is_pawn and abs(tr - fr) == 2
            self.half = 0 if (is_pawn or is_capture or is_double_push) else self.half + 1
            if mover == "w":
                self.full += 1

        self.prev_grid = self.grid
        self.grid = grid
        self._expect_change_at = 0.0
        # the pick is keyed on the fen but the fen is recomputed below; drop it
        # here so a move that changed the position always gets a fresh decision.
        self._clear_pending_play()
        fen = build_fen(grid, self.turn, self.castling, getattr(self, "_ep", "-"),
                        self.half, self.full, self._doubt)
        if fen != self.last_fen:
            self.last_fen = fen
            self.last_uci = None
            self.lines.clear()
            self._warned_fen = ""
            if self.overlay:
                self.overlay.clear()
            debuglog.event("board_commit", fen=fen, move=self.last_move, unknown=unknown)
            self._analyze_current()
        self._redraw()

    # ---- live loop

    def _resync(self, grid, reason: str = "no_match") -> None:
        """commit an unexplained board change by trusting the screen.

        instead of freezing on the old board when a move can't be matched,
        adopt what the screen shows and re-derive the side to move from which
        colors changed. the legality gate still keeps arrows honest.
        """
        prev = self.grid
        self.turn = vision.infer_turn(prev, grid, self.turn)
        self.prev_grid = prev
        self.grid = grid
        self._expect_change_at = 0.0
        self._clear_pending_play()
        self.last_move = None
        self.castling = vision.update_castling(self.castling, grid)
        self._ep = "-"
        self.half = 0
        if prev is not None:
            self.full += 1
        self._state("board resynced")
        fen = build_fen(grid, self.turn, self.castling, self._ep, self.half,
                        self.full, self._doubt)
        debuglog.event("resync", reason=reason, fen=fen,
                       prev_fen=self.last_fen or "")
        if fen != self.last_fen:
            self.last_fen = fen
            self.last_uci = None
            self.lines.clear()
            self._warned_fen = ""
            if self.overlay:
                self.overlay.clear()
            self._analyze_current()
        self._redraw()

    def _toggle_live(self) -> None:
        if self.running:
            self.running = False
            self.btn_live.configure(text="start live", bg="#263326", fg="#dff0df")
            self._state("stopped")
            if self.overlay:
                self.overlay.clear()
            return
        if not self.templates:
            self._state("learn pieces first")
            return
        if not self.engine_ready:
            self._state("start the engine first")
            return
        if not self.cfg.get("board_rect"):
            self._state("calibrate first")
            return
        self._bad_streak = 0
        self.running = True
        self.btn_live.configure(text="stop live", bg="#3a2323", fg="#ffd0d0")
        self._state("live")
        self._read_once()
        self._tick()

    def _tick(self) -> None:
        if not self.running:
            return
        try:
            self._read_once()
        except Exception as exc:
            self._state(f"read error: {exc}")
        self._maybe_fix_drift()
        # engine watchdog: if the process is gone, restart it; if it is alive
        # but silent, kick it. the old watchdog only re-sent the analysis, so a
        # dead engine stayed dead forever.
        if self.running and self.last_fen:
            if self.engine is None or not self.engine.alive():
                if (not self._restart_scheduled
                        and time.monotonic() - self._last_engine_restart > 3.0):
                    self._last_engine_restart = time.monotonic()
                    debuglog.event("watchdog_restart_engine")
                    self._restart_count += 1
                    self._restart_scheduled = True
                    self._start_engine()
            elif self.engine_ready and time.monotonic() - self._last_activity > 10.0:
                self.searching = False
                debuglog.event("watchdog_kick")
                self._analyze_current()
        if self.overlay:
            self.overlay.show()
        self.root.after(int(self.cfg.get("poll_ms", 250)), self._tick)

    def _maybe_fix_drift(self) -> None:
        """re-locate the board when reads look wrong, at most every 15 s.

        the rect can drift because the page scrolled, the window was resized or
        the user re-calibrated sloppily. a full re-locate on every poll would
        be expensive (300 ms of pixel work per call) and would fight the
        overlay, so it only runs while reads are actually failing.
        """
        if not self.cfg.get("auto_align", True):
            return
        now = time.monotonic()
        if now - self._last_drift_check < 15.0:
            return
        # only worth re-locating when the current rect is producing garbage
        if self._bad_streak < 2 and self._last_unknown <= 4:
            return
        self._last_drift_check = now
        rect = self.cfg.get("board_rect")
        if not rect:
            return
        x, y, w, h = rect
        pad = max(24, int(w * 0.18))
        vx, vy, vw, vh = vision.virtual_screen()
        gx = max(vx, int(x) - pad)
        gy = max(vy, int(y) - pad)
        gw = min(vx + vw, int(x) + int(w) + pad) - gx
        gh = min(vy + vh, int(y) + int(h) + pad) - gy
        if gw < 64 or gh < 64:
            return
        try:
            data, stride = vision.grab((gx, gy, gw, gh))
        except Exception:
            return
        found = vision.autocalibrate(data, stride, gw, gh)
        if not found:
            try:
                data, stride = vision.grab((gx, gy, gw, gh))
                found = vision.autocalibrate(data, stride, gw, gh)
            except Exception:
                return
        if not found:
            return
        fx, fy, side = found
        rx = int(round(fx)) + gx
        ry = int(round(fy)) + gy
        rs = int(round(side))
        # a drift worth fixing is small but real; a jump means the detector
        # locked onto some other grid (a table, a chat column) and must be
        # ignored, otherwise it would relocate the overlay off the board.
        if abs(rs - w) > max(8, w * 0.12):
            debuglog.event("drift_rejected", before=[x, y, w],
                           proposed=[rx, ry, rs])
            return
        if (rx, ry, rs) == (x, y, w):
            return
        self.cfg["board_rect"] = [rx, ry, rs, rs]
        vision.save_json(CONFIG_PATH, self.cfg)
        if self.overlay:
            self.overlay.resize((rx, ry, rs, rs), bool(self.cfg.get("flipped")))
        self._bad_streak = 0
        self._unclean_streak = 0
        self.prev_grid = None
        debuglog.event("drift_fixed", before=[x, y, w], after=[rx, ry, rs])
        self._state("board recentred")

    def _maybe_start(self) -> None:
        # a stale config can say "I play black" while the board is still read
        # unflipped. chess.com shows your own pieces at the bottom, so those two
        # settings must agree; with them out of sync the app reads the mirrored
        # board and waits for the opponent's turn all game.
        if self.cfg.get("my_color") == "b" and not self.cfg.get("flipped"):
            self.cfg["flipped"] = True
            self.var_flip.set(True)
            self._save_cfg()
            debuglog.event("orientation_normalised", my_color="b", flipped=True)
        rect = self.cfg.get("board_rect")
        if rect:
            self.overlay = Overlay(self.root, tuple(rect), bool(self.cfg.get("flipped")))
            self.overlay.hide()
        path = self.cfg.get("engine_path", "")
        if path and os.path.isfile(path) and not self.engine:
            self._start_engine()

    def _reset(self) -> None:
        self.prev_grid = None
        self.grid = None
        self.turn = "w"
        self.castling = "KQkq"
        self.half, self.full = 0, 1
        self.last_fen = ""
        self.last_uci = None
        self.last_move = None
        self.last_auto_uci = ""
        self.last_auto_ts = 0.0
        self._warned_fen = ""
        self._ep = "-"
        self._clear_pending_play()
        self.humanizer = Humanizer(self._rating())
        if self.overlay:
            self.overlay.clear()
        self._state("reset")
        debuglog.event("reset")

    # ---- render

    def _best_uci(self) -> str | None:
        entries = [self.lines[k] for k in sorted(self.lines) if self.lines[k].get("pv")]
        ep = getattr(self, "_ep", "-")
        doubt = self._doubt
        for entry in entries:
            uci = entry["pv"][0]
            if len(uci) >= 4 and move_legal_on_grid(
                self.grid, uci[0:2], uci[2:4], self.turn, ep, doubt
            ):
                return uci
        if self.last_uci and len(self.last_uci) >= 4 and move_legal_on_grid(
            self.grid, self.last_uci[0:2], self.last_uci[2:4], self.turn, ep, doubt
        ):
            return self.last_uci
        return None

    def _human_candidates(self):
        """legal (uci, cp) candidates for the humanizer, best first.

        cp is from the mover's point of view: stockfish reports score relative
        to the side to move, which is what `turn` is here. mates are mapped
        onto +-MATE so the sorter ranks them last and the picker's mate lock
        recognises them.
        """
        ep = getattr(self, "_ep", "-")
        doubt = self._doubt
        out = []
        for key in sorted(self.lines):
            entry = self.lines[key]
            pv = entry.get("pv") or []
            score = entry.get("score") or {}
            if not pv:
                continue
            uci = pv[0]
            if len(uci) < 4:
                continue
            if not move_legal_on_grid(self.grid, uci[0:2], uci[2:4], self.turn, ep, doubt):
                continue
            val = int(score.get("val", 0))
            if score.get("kind") == "mate":
                cp = MATE * (1 if val > 0 else -1)
            else:
                cp = val
            out.append((uci, cp))
        if not out and self.last_uci and len(self.last_uci) >= 4 and move_legal_on_grid(
            self.grid, self.last_uci[0:2], self.last_uci[2:4], self.turn, ep, doubt
        ):
            out.append((self.last_uci, 0))
        return out

    def _human_ctx(self):
        ctx = ctx_from_fen(self.last_fen, ply=2 * max(0, self.full - 1))
        ctx["pieces"] = sum(1 for row in self.grid for p in row if p) if self.grid else 32
        return ctx

    def _play_human(self) -> None:
        """same contract as _play_best, but the move and the delay are human.

        the pick is made once per position (`_pending_play` keyed on the fen)
        and then waited out. re-rolling every poll would click whatever came
        due first and could drift onto a different move mid-think.
        """
        if self.pending_fen:
            return
        rect = self.cfg.get("board_rect")
        if not rect:
            return
        now = time.monotonic()

        if self._pending_fen != self.last_fen or self._pending_play is None:
            cands = self._human_candidates()
            if not cands:
                return
            ctx = self._human_ctx()
            uci, info = self.humanizer.pick(cands, ctx)
            spread = cands[0][1] - cands[-1][1] if len(cands) > 1 else 0
            think = self.humanizer.think_seconds(ctx, spread_cp=spread,
                                                 forced=len(cands) == 1)
            self._pending_play = {
                "uci": uci, "due": now + think, "think": think,
                "shown_left": None, "info": info,
            }
            self._pending_fen = self.last_fen
            debuglog.event("humanize_pick", uci=uci, think_s=think,
                           pool=len(cands), **info)
            self._state(f"thinking {think:.0f}s")
            return

        pending = self._pending_play
        if now < pending["due"]:
            left = int(pending["due"] - now)
            if left != pending.get("shown_left"):
                pending["shown_left"] = left
                self._state(f"thinking {left}s")
            return
        if self._expect_change_at > 0 and now < self._expect_change_at:
            return

        # keep the same move for a retry: re-deciding after a click that did
        # not register could swap it for a different (worse) one mid-position.
        self._pending_play = {
            "uci": pending["uci"], "due": now + 2.5, "think": 2.5,
            "shown_left": None, "info": pending["info"], "retry": True,
        }
        self._pending_fen = self.last_fen
        self._fire_move(pending["uci"], rect)

    def _fire_move(self, uci: str, rect) -> None:
        if not uci or len(uci) < 4:
            return
        fr = uci[0:2]
        to = uci[2:4]
        promo = uci[4].lower() if len(uci) > 4 else None
        fx, fy = square_screen_xy(fr, tuple(rect), bool(self.cfg.get("flipped")))
        tx, ty = square_screen_xy(to, tuple(rect), bool(self.cfg.get("flipped")))
        self._state(f"auto {format_move(uci)}")
        debuglog.event("auto_click", uci=uci, retry=uci == self.last_auto_uci)
        self.last_auto_uci = uci
        self.last_auto_ts = time.monotonic()
        self._expect_change_at = self.last_auto_ts + 2.0
        threading.Thread(
            target=self._send_click_move,
            args=(fx, fy, tx, ty, to, promo, tuple(rect), bool(self.cfg.get("flipped"))),
            daemon=True,
        ).start()

    def _play_best(self) -> None:
        if self.pending_fen:
            return
        uci = self._best_uci()
        if not uci or len(uci) < 4:
            return
        rect = self.cfg.get("board_rect")
        if not rect:
            return
        now = time.monotonic()
        retry = uci == self.last_auto_uci
        if retry:
            # never spam the same move while we are still waiting for the
            # click's effect to appear on the board; if it never appears,
            # the deadline passes and we retry once.
            if self._expect_change_at > 0 and now < self._expect_change_at:
                return
        self.last_auto_uci = uci
        self.last_auto_ts = now
        self._expect_change_at = now + 2.0

        fr = uci[0:2]
        to = uci[2:4]
        promo = uci[4].lower() if len(uci) > 4 else None
        fx, fy = square_screen_xy(fr, tuple(rect), bool(self.cfg.get("flipped")))
        tx, ty = square_screen_xy(to, tuple(rect), bool(self.cfg.get("flipped")))
        self._state(f"auto {format_move(uci)}")
        debuglog.event("auto_click", uci=uci, retry=retry)
        threading.Thread(
            target=self._send_click_move,
            args=(fx, fy, tx, ty, to, promo, tuple(rect), bool(self.cfg.get("flipped"))),
            daemon=True,
        ).start()

    def _send_click_move(self, fx, fy, tx, ty, to, promo, rect, flipped) -> None:
        try:
            click_screen(fx, fy)
            time.sleep(0.08)
            click_screen(tx, ty)
            if promo:
                click_promotion(to, promo, rect, flipped)
        except Exception as exc:
            debuglog.event("auto_click_failed", error=str(exc))
            self.root.after(0, lambda: self._state(f"auto failed: {exc}"))

    def _redraw(self) -> None:
        if not self.overlay:
            return
        if not self.cfg.get("show_arrows", True):
            self.overlay.clear()
            return

        my = self.cfg.get("my_color", "w")
        if self.cfg.get("only_my_turn", True) and self.turn != my:
            self.overlay.clear()
            return

        moves = []
        entries = [self.lines[k] for k in sorted(self.lines) if self.lines[k].get("pv")]
        had_suggestions = bool(entries) or bool(self.last_uci)
        if not had_suggestions:
            if time.monotonic() - self._last_arrows_ts > 5.0:
                self._last_arrows_ts = time.monotonic()
                debuglog.event("arrows_none", turn=self.turn, my=my)
        ep = getattr(self, "_ep", "-")
        doubt = self._doubt
        for entry in entries[: int(self.cfg.get("multipv", 2))]:
            uci = entry["pv"][0]
            if len(uci) >= 4 and move_legal_on_grid(
                self.grid, uci[0:2], uci[2:4], self.turn, ep, doubt
            ):
                moves.append(uci)
        if not moves and self.last_uci and len(self.last_uci) >= 4 and move_legal_on_grid(
            self.grid, self.last_uci[0:2], self.last_uci[2:4], self.turn, ep, doubt
        ):
            moves = [self.last_uci]

        if not moves:
            self.overlay.clear()
            if had_suggestions and self.last_fen != self._warned_fen:
                self._warned_fen = self.last_fen
                self._state("suggestions blocked by visible board — reset position?")
                debuglog.event("arrows_blocked", fen=self.last_fen)
            return

        # coalesce redraws: the engine emits many shallow, unstable PVs early
        # in a search; drawing all of them is what made arrows flicker. only
        # redraw when the arrow set changed or >0.5s elapsed.
        now = time.monotonic()
        if moves != self._prev_drawn or now - self._last_arrows_ts > 0.5:
            self.overlay.draw(moves, None)
            self.overlay.show()
            self._prev_drawn = list(moves)
            self._last_arrows_ts = now
            debuglog.event("arrows_drawn", moves=moves)

        if self.cfg.get("auto_move") and self.turn == my and not self.searching:
            if self._humanize_on():
                self._play_human()
            else:
                self._play_best()

    def _update_meta(self) -> None:
        base = f"depth {self._last_depth} | {self.turn} to move | "
        base += "flipped" if self.cfg.get("flipped") else "normal"
        if self.candidate_count > 0 and self.running:
            base += " | pending read…"
        if self.running and self._last_unknown > 0:
            base += f" | {self._last_unknown} unk"
        if self.running and self._last_min_margin < 0.10:
            base += " | weak"
        if hasattr(self, "lbl_human"):
            self.lbl_human.configure(text=self._human_status())
        self.lbl_meta.configure(text=base)

    def _human_status(self) -> str:
        """what the humanizer is doing right now, for the meta line."""
        if not self._humanize_on():
            return ""
        p = self._pending_play
        if not p:
            return f"human {self._rating()}"
        left = max(0, int(p["due"] - time.monotonic()))
        return f"human {self._rating()} | {format_move(p['uci'])} in {left}s"

    def _clear_pending_play(self) -> None:
        """drop a decided-but-not-yet-played move.

        called whenever the position or the player's side changes underneath
        the pending pick: playing a move decided for a board that no longer
        exists is the one way this path can click the wrong square.
        """
        self._pending_play = None
        self._pending_fen = ""

    def _render_lines(self) -> None:
        entries = [self.lines[k] for k in sorted(self.lines) if self.lines[k].get("pv")]
        best_uci = self._best_uci()
        if not entries and not best_uci:
            self._redraw()
            return
        if entries:
            best = entries[0]
            self.lbl_eval.configure(text=format_score(best.get("score"), self.turn))
            self.lbl_best.configure(text=f"best: {format_move(best['pv'][0])}")
            self._last_depth = best.get("depth", 0)
            self._update_meta()
            rows = []
            for idx, entry in enumerate(entries[: int(self.cfg.get("multipv", 2))], 1):
                pv = " ".join(format_move(m) for m in entry["pv"][:6])
                rows.append(f"{idx}. {format_score(entry.get('score'), self.turn):>7}  {pv}")
            self.lines_box.configure(state="normal")
            self.lines_box.delete("1.0", "end")
            self.lines_box.insert("1.0", "\n".join(rows))
            self.lines_box.configure(state="disabled")
        elif best_uci:
            self.lbl_best.configure(text=f"best: {format_move(best_uci)}")
        self._redraw()

    def _state(self, text: str) -> None:
        self.lbl_state.configure(text=text[:40])

    def on_close(self) -> None:
        self.running = False
        if self.engine:
            self.engine.quit()
        if self.overlay:
            try:
                self.overlay.win.destroy()
            except Exception:
                pass
        self.root.destroy()


def main() -> None:
    vision.enable_dpi_awareness()
    root = tk.Tk()
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()


if __name__ == "__main__":
    main()

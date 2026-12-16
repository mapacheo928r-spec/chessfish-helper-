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
HUMAN_ARROW = "#508cff"  # azul: jugada sugerida por el humanize (puede ser error)
HUMAN_MIN_MULTIPV = 5  # candidate pool the humanizer needs to pick a worse move from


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
        self.engine_ready = False
        self._closed = False
        self._start_failed = False

    def _emit(self, line: str) -> None:
        """tag every message with this engine's generation.

        the reader thread of a discarded engine must never be able to steer
        the app: it would report `ready`/`exit` for a process nobody owns and
        trigger a restart storm.
        """
        self.on_line((self.gen, line))

    def start(self) -> None:
        flags = 0
        info = None
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW
            info = subprocess.STARTUPINFO()
            info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        try:
            self.proc = subprocess.Popen(
                [self.path], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, bufsize=1,
                creationflags=flags, startupinfo=info,
            )
        except Exception as exc:
            self._emit(f"__error__ {exc}")
            self.proc = None
            self._start_failed = True
            return
        proc = self.proc
        threading.Thread(target=self._read_loop, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(proc,), daemon=True).start()
        # give the engine a moment to start
        time.sleep(0.3)
        if proc.poll() is not None:
            self._start_failed = True
            self.ready = False
            self.engine_ready = False
            self._emit(f"__error__ engine exited with code {proc.returncode}")
            return
        self.send("uci")

    def _read_loop(self, proc) -> None:
        assert proc.stdout
        try:
            for line in proc.stdout:
                line = line.rstrip("\r\n")
                if line:
                    self._emit(line)
        except Exception as exc:
            self._emit(f"__error__ {exc}")
        finally:
            if not self._closed:
                self._emit("__exit__")

    def _read_stderr(self, proc) -> None:
        assert proc.stderr
        try:
            for line in proc.stderr:
                line = line.rstrip("\r\n")
                if line:
                    self._emit(f"__stderr__ {line}")
        except Exception:
            pass

    def send(self, cmd: str) -> None:
        with self.lock:
            proc = self.proc
            if self._start_failed:
                return
            if not proc or not proc.stdin or proc.poll() is not None:
                self.ready = False
                self.engine_ready = False
                self._start_failed = True
                return
            try:
                proc.stdin.write(cmd + "\n")
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                self.ready = False
                self.engine_ready = False
                self._start_failed = True
                self._emit(f"__error__ {exc}")

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and not self._start_failed

    def analyze(self, fen: str, depth: int, multipv: int) -> None:
        self.send("stop")
        self.send(f"setoption name MultiPV value {multipv}")
        self.send(f"position fen {fen}")
        self.send(f"go depth {depth}")

    def stop(self) -> None:
        self.send("stop")

    def quit(self) -> None:
        self._closed = True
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
MAX_PIECES = 32


def position_playable(grid, turn: str) -> tuple[bool, str]:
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

    other = "b" if turn == "w" else "w"
    if side_in_check(grid, other):
        return False, f"{other} in check but {turn} to move"
    return True, ""


BLOCKER_ORDER = ("N", "B", "R", "Q", "P")


def _piece_counts(grid) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in grid:
        for p in row:
            if p:
                counts[p] = counts.get(p, 0) + 1
    return counts


def add_doubt_blockers(grid, doubt, turn: str):
    g = [list(row) for row in grid]
    if not doubt:
        return g
    counts = _piece_counts(grid)
    black = turn == "w"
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
            if kind == "P" and r in (0, 7):
                continue
            chosen = kind
            break
        if chosen is None:
            continue
        free[chosen] -= 1
        budget -= 1
        g[r][c] = chosen.lower() if black else chosen
    return g


def build_fen(grid, turn: str, castling: str, ep: str, half: int, full: int,
              doubt=None) -> str:
    g = add_doubt_blockers(grid, doubt, turn)
    placement = vision.grid_to_placement(g)
    fen = f"{placement} {turn} {castling} {ep} {half} {full}"
    if doubt:
        ok, _why = fen_playable(fen)
        if not ok:
            plain = f"{vision.grid_to_placement(grid)} {turn} {castling} {ep} {half} {full}"
            ok2, _why2 = fen_playable(plain)
            if ok2:
                return plain
    return fen


def grid_from_fen(fen: str):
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
    grid, turn = grid_from_fen(fen)
    if grid is None or turn not in ("w", "b"):
        return False, "unparseable fen"
    return position_playable(grid, turn)


def infer_ep(prev_grid, grid, turn_that_moved: str) -> str:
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
        for lr, lc, lp in lost:
            for gr, gc, gp in gained:
                if lp.upper() not in ("K", "R") or lr != gr:
                    continue
                if lp.upper() == "K" and gc in (2, 6) and lc == 4:
                    return sq((lr, lc)), sq((gr, gc))
                if lp.upper() == "R" and gc in (3, 5) and lc in (0, 7):
                    return sq((lr, lc)), sq((gr, gc))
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

            hwnd = user32.GetAncestor(self.win.winfo_id(), 2)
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
            color = HUMAN_ARROW if idx > 0 else ARROW_COLORS[0]
            self.canvas.create_line(
                x1, y1, x2, y2, fill=color,
                width=width if idx == 0 else max(2, width - 3),
                arrow=tk.LAST, arrowshape=(sq * 0.34, sq * 0.42, sq * 0.16),
                capstyle=tk.ROUND, joinstyle=tk.ROUND,
            )


# ---------------------------------------------------------------- calibration

class Calibrator:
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
        root.geometry("420x560+40+40")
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
        self._autocalibrate_running = False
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
        self._pending_play: dict | None = None
        self._pending_fen = ""
        self._arrow_show_until = 0.0  # cuándo desaparece la flecha humana

        self._build_ui()
        self.root.after(120, self._drain)
        self.root.after(120, self._maybe_start)

    # ---- ui

    def _build_ui(self) -> None:
        self._build_ui_new()

    def _build_ui_new(self) -> None:
        pal = {
            "bg": "#111014",
            "surface": "#1a1720",
            "surface2": "#221f2a",
            "border": "#2e2a38",
            "fg": "#e8e6ef",
            "muted": "#8b8798",
            "accent": "#4ecb8b",
        }
        pal["ui"] = tkfont.Font(family="Segoe UI", size=9)
        pal["ui_b"] = tkfont.Font(family="Segoe UI", size=10, weight="bold")
        pal["ui_sm"] = tkfont.Font(family="Segoe UI", size=8)
        pal["mono"] = tkfont.Font(family="Consolas", size=9)
        pal["mono_b"] = tkfont.Font(family="Consolas", size=10, weight="bold")
        self._ui = pal
        bg, surface, surface2 = pal["bg"], pal["surface"], pal["surface2"]
        border, fg, muted, accent = pal["border"], pal["fg"], pal["muted"], pal["accent"]

        self.root.configure(bg=bg)
        self.root.attributes("-alpha", 0.99)

        # ---------- header ----------
        head = tk.Frame(self.root, bg=surface, highlightbackground=border, highlightthickness=1)
        head.pack(fill="x", padx=12, pady=(12, 8))
        tk.Label(head, text="\u25c6  Chess Fish Helper", bg=surface, fg=accent,
                 font=pal["ui_b"]).pack(side="left", padx=14, pady=10)
        self.lbl_state = tk.Label(head, text="idle", bg=surface, fg=muted, font=pal["ui_sm"])
        self.lbl_state.pack(side="right", padx=14)

        # ---------- eval card ----------
        card = tk.Frame(self.root, bg=surface, highlightbackground=border, highlightthickness=1)
        card.pack(fill="x", padx=12, pady=(0, 8))
        self.lbl_eval = tk.Label(card, text="--", bg=surface, fg=fg,
                                 font=tkfont.Font(family="Segoe UI Semibold", size=26))
        self.lbl_eval.pack(pady=(12, 0))
        self.lbl_best = tk.Label(card, text="best: --", bg=surface, fg=accent, font=pal["mono_b"])
        self.lbl_best.pack(pady=(2, 2))
        self.lbl_meta = tk.Label(card, text="calibrate the board, then learn pieces",
                                 bg=surface, fg=muted, font=pal["ui_sm"],
                                 wraplength=370, justify="center")
        self.lbl_meta.pack(pady=(0, 12))

        self.lines_box = tk.Text(self.root, height=6, bg=surface2, fg="#c9c6d4", relief="flat",
                                 font=pal["mono"], wrap="word", padx=12, pady=8,
                                 highlightbackground=border, highlightthickness=1,
                                 insertbackground=fg, selectbackground=border)
        self.lines_box.pack(fill="x", padx=12)
        self.lines_box.configure(state="disabled")

        # ---------- engine ----------
        eng = tk.Frame(self.root, bg=bg)
        eng.pack(fill="x", padx=12, pady=(10, 0))
        self.entry_engine = tk.Entry(eng, bg=surface2, fg=fg, insertbackground=fg,
                                     relief="flat", font=pal["ui"],
                                     highlightbackground=border, highlightthickness=1,
                                     highlightcolor=accent, bd=0)
        self.entry_engine.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 6))
        self.entry_engine.insert(0, self.cfg.get("engine_path", ""))
        b = self._mkbtn(eng, "\u2026", self._pick_engine, "ghost", width=3)
        b.pack(side="left", padx=(0, 6))
        b = self._mkbtn(eng, "start", self._start_engine, "accent", width=7)
        b.pack(side="left")

        # ---------- board actions ----------
        row1 = tk.Frame(self.root, bg=bg)
        row1.pack(fill="x", padx=12, pady=(8, 0))
        b = self._mkbtn(row1, "calibrate", self._calibrate)
        b.pack(side="left", expand=True, fill="x", padx=(0, 5))
        self.btn_auto = self._mkbtn(row1, "auto", self._autocalibrate)
        self.btn_auto.pack(side="left", expand=True, fill="x", padx=(0, 5))
        b = self._mkbtn(row1, "learn pieces", self._learn)
        b.pack(side="left", expand=True, fill="x", padx=(0, 5))
        b = self._mkbtn(row1, "scan once", self._scan_once)
        b.pack(side="left", expand=True, fill="x")

        # ---------- live / reset ----------
        row2 = tk.Frame(self.root, bg=bg)
        row2.pack(fill="x", padx=12, pady=(7, 0))
        self.btn_live = self._mkbtn(row2, "start live", self._toggle_live, "go")
        self.btn_live.pack(side="left", expand=True, fill="x", padx=(0, 5))
        b = self._mkbtn(row2, "reset", self._reset)
        b.pack(side="left", expand=True, fill="x", padx=(0, 5))
        b = self._mkbtn(row2, "logs", self._open_log)
        b.pack(side="left", expand=True, fill="x")

        # ---------- options panel ----------
        self.var_flip = tk.BooleanVar(value=bool(self.cfg.get("flipped")))
        self.var_arrows = tk.BooleanVar(value=bool(self.cfg.get("show_arrows", True)))
        self.var_myturn = tk.BooleanVar(value=bool(self.cfg.get("only_my_turn", True)))
        self.var_auto = tk.BooleanVar(value=bool(self.cfg.get("auto_move", False)))
        self.var_myside = tk.StringVar(value=self.cfg.get("my_color", "w"))
        self.var_human = tk.BooleanVar(value=bool(self.cfg.get("humanize", False)))
        self.var_rating = tk.StringVar(value=str(self.cfg.get("human_rating", 1800)))
        self.var_depth = tk.StringVar(value=str(self.cfg.get("depth", 14)))

        def _styled_menu(parent, var, values, cmd):
            mb = tk.Menubutton(parent, textvariable=var, bg=surface2, fg=fg,
                               activebackground="#332e40", activeforeground=fg,
                               relief="flat", font=pal["ui"], bd=0,
                               highlightthickness=1, highlightbackground=border,
                               cursor="hand2", width=6, anchor="center", indicatoron=False)
            menu = tk.Menu(mb, tearoff=0, bg=surface2, fg=fg, relief="flat", bd=0,
                           activebackground="#332e40", activeforeground=fg,
                           font=pal["ui"])
            for v in values:
                menu.add_radiobutton(label=v, variable=var, value=v, command=cmd)
            mb.configure(menu=menu)
            return mb

        self._styled_menu = _styled_menu

        opt = tk.Frame(self.root, bg=surface, highlightbackground=border, highlightthickness=1)
        opt.pack(fill="x", padx=12, pady=(0, 8))
        opt_in = tk.Frame(opt, bg=surface)
        opt_in.pack(fill="x", padx=14, pady=11)
        self._mkswitch(opt_in, "flipped", self.var_flip, self._on_flip).pack(side="left")
        self._mkswitch(opt_in, "arrows", self.var_arrows, self._save_cfg).pack(side="left", padx=(16, 0))
        self._mkswitch(opt_in, "my turn", self.var_myturn, self._save_cfg).pack(side="left", padx=(16, 0))
        self._mkswitch(opt_in, "auto", self.var_auto, self._save_cfg).pack(side="left", padx=(16, 0))

        opt2 = tk.Frame(self.root, bg=surface, highlightbackground=border, highlightthickness=1)
        opt2.pack(fill="x", padx=12, pady=(0, 10))
        opt2_in = tk.Frame(opt2, bg=surface)
        opt2_in.pack(fill="x", padx=14, pady=11)
        self._mkswitch(opt2_in, "human", self.var_human, self._on_human).pack(side="left")
        tk.Label(opt2_in, text="rating", bg=surface, fg=muted,
                 font=pal["ui_sm"]).pack(side="left", padx=(18, 6))
        _styled_menu(opt2_in, self.var_rating,
                     ["1200", "1500", "1800", "2000", "2200", "2400",
                      "2600", "2800", "3000", "3200", "3500"],
                     lambda: self._on_human()).pack(side="left")
        tk.Label(opt2_in, text="depth", bg=surface, fg=muted,
                 font=pal["ui_sm"]).pack(side="left", padx=(16, 6))
        _styled_menu(opt2_in, self.var_depth,
                     ["10", "12", "14", "16", "18", "20"],
                     lambda: self._on_depth()).pack(side="left")
        tk.Label(opt2_in, text="side", bg=surface, fg=muted,
                 font=pal["ui_sm"]).pack(side="left", padx=(16, 6))
        _styled_menu(opt2_in, self.var_myside, ["w", "b"],
                     lambda: self._on_myside()).pack(side="left")

        hint = tk.Frame(self.root, bg=bg)
        hint.pack(fill="x", padx=12, pady=(0, 0))
        self.lbl_human = tk.Label(hint, text="", bg=bg, fg=muted, font=pal["ui_sm"])
        self.lbl_human.pack(side="left")
        tk.Label(hint, text="brute force = turn off 'human'", bg=bg, fg=accent,
                 font=pal["ui_sm"]).pack(side="right")

        tip = tk.Frame(self.root, bg=bg)
        tip.pack(fill="x", padx=12, pady=(8, 12))
        tk.Label(tip, text="auto  \u2192  learn pieces  \u2192  start live", bg=bg, fg="#4a4655",
                 font=pal["ui_sm"]).pack(anchor="center")

    # ---- ui helpers

    def _mkbtn(self, parent, text, cmd, kind="ghost", **kw):
        pal = self._ui
        styles = {
            "ghost":  (pal["surface2"], pal["fg"], "#332e40"),
            "accent": ("#1f7a52", "#eafff4", "#2a9a6a"),
            "go":     ("#1f7a52", "#eafff4", "#2a9a6a"),
            "stop":   ("#7a2f38", "#ffe6e9", "#a03a46"),
            "danger": ("#7a2f38", "#ffe6e9", "#a03a46"),
        }
        base_bg, base_fg, hov = styles.get(kind, styles["ghost"])
        b = tk.Button(parent, text=text, command=cmd, bg=base_bg, fg=base_fg,
                      activebackground=hov, activeforeground=base_fg,
                      relief="flat", font=pal["ui"], cursor="hand2",
                      highlightthickness=1, highlightbackground=pal["border"],
                      highlightcolor=pal["border"], bd=0, **kw)
        b._base_bg, b._base_fg, b._hov = base_bg, base_fg, hov
        b._active = False
        b.bind("<Enter>", lambda _e: b.configure(bg=b._hov))
        b.bind("<Leave>", lambda _e: b.configure(bg=b._base_bg))
        return b

    def _btn_set_kind(self, btn, kind):
        styles = {
            "ghost":  (self._ui["surface2"], self._ui["fg"], "#332e40"),
            "accent": ("#1f7a52", "#eafff4", "#2a9a6a"),
            "go":     ("#1f7a52", "#eafff4", "#2a9a6a"),
            "stop":   ("#7a2f38", "#ffe6e9", "#a03a46"),
            "danger": ("#7a2f38", "#ffe6e9", "#a03a46"),
        }
        base_bg, base_fg, hov = styles.get(kind, styles["ghost"])
        btn._base_bg, btn._base_fg, btn._hov = base_bg, base_fg, hov
        btn.configure(bg=base_bg, fg=base_fg, activebackground=hov,
                      activeforeground=base_fg)

    def _btn_set_enabled(self, btn, on):
        if on:
            btn.configure(state="normal", cursor="hand2",
                          bg=btn._base_bg, fg=btn._base_fg)
        else:
            btn.configure(state="disabled", cursor="arrow",
                          bg="#191620", fg="#5a5566")

    def _mkswitch(self, parent, text, var, cmd):
        pal = self._ui
        wrap = tk.Frame(parent, bg=pal["bg"])
        cv = tk.Canvas(wrap, width=34, height=17, bg=pal["bg"],
                       highlightthickness=0, bd=0, cursor="hand2")
        cv.pack(side="left")
        tk.Label(wrap, text=text, bg=pal["bg"], fg=pal["fg"],
                 font=pal["ui"], cursor="hand2").pack(side="left", padx=(7, 0))

        t0, t1 = 3, 14

        def draw(*_a):
            cv.delete("all")
            on = bool(var.get())
            track = pal["accent"] if on else "#3b3547"
            cv.create_oval(2, t0, 16, t1, fill=track, outline=track)
            cv.create_oval(18, t0, 32, t1, fill=track, outline=track)
            cv.create_rectangle(9, t0, 25, t1, fill=track, outline=track)
            kx = 24 if on else 10
            cv.create_oval(kx - 5.5, t0 + 2.2, kx + 5.5, t1 - 2.2,
                           fill="#ffffff" if on else "#a8a3b6", outline="")

        def toggle(_e=None):
            var.set(not var.get())
            try:
                cmd()
            finally:
                draw()

        for w in (cv, wrap):
            w.bind("<Button-1>", toggle)
        for child in wrap.winfo_children():
            child.bind("<Button-1>", toggle)
        try:
            var.trace_add("write", draw)
        except Exception:
            pass
        draw()
        return wrap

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
        self.humanizer = Humanizer(self._rating())
        self._pending_play = None
        self._pending_fen = ""
        self._save_cfg()
        on = bool(self.var_human.get())
        self._update_meta()
        self._state(f"human {self._rating()}" if on else "human off")
        debuglog.event("humanize_set", enabled=on, rating=self._rating())
        if self.running and self.last_fen and on:
            self._analyze_current()

    def _humanize_on(self) -> bool:
        return bool(self.cfg.get("humanize", False))

    def _auto_move_on(self) -> bool:
        return bool(self.cfg.get("auto_move", False))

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
        self._save_cfg()
        side = self.var_myside.get()
        want = side == "b"
        if bool(self.cfg.get("flipped")) != want:
            self.cfg["flipped"] = want
            self.var_flip.set(want)
            self._save_cfg()
            if self.overlay and self.cfg.get("board_rect"):
                self.overlay.resize(tuple(self.cfg["board_rect"]), want)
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
        if not path:
            self._state("engine path empty — select stockfish.exe")
            return
        if not os.path.isfile(path):
            self._state("engine path invalid — not a file")
            return
        if not path.lower().endswith(".exe"):
            self._state("engine path must be stockfish.exe")
            return
        if self.engine and self.engine.alive() and self.engine_ready and not force:
            return
        if self.engine:
            old = self.engine
            self.engine = None
            old.quit()
        self.engine_ready = False
        self.searching = False
        self.pending_fen = None
        self._start_failed = False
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
        if gen != self._engine_gen:
            return
        if line == "__exit__":
            self.engine_ready = False
            self.searching = False
            self._state("engine exited")
            debuglog.event("engine_exit", restart_count=self._restart_count)
            if self._start_failed:
                self._state("engine failed to start — check stockfish path")
                return
            if self.running and not self._restart_scheduled and self._restart_count < 3:
                self._restart_scheduled = True
                self._restart_count += 1
                delay = min(8000, 1200 * self._restart_count)
                self.root.after(delay, self._start_engine)
                self._state(f"engine exited — restarting ({self._restart_count})")
            elif self._restart_count >= 3:
                self._state("engine failed — stopped restarting (check stockfish path)")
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
            if self._restart_count:
                debuglog.event("engine_restart_ok", attempts=self._restart_count)
            self._restart_count = 0
            self._restart_scheduled = False
            if self.running:
                self._analyze_current()
            return
        if line.startswith("info "):
            if self.pending_fen:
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
        if self._autocalibrate_running:
            return
        self._autocalibrate_running = True
        self.btn_auto.configure(state="disabled", cursor="arrow", bg="#191620", fg="#5a5566")
        self._state("looking for the board")

        def worker():
            vx, vy, vw, vh = vision.virtual_screen()
            gx = max(vx, 0)
            gy = max(vy, 0)
            gw = min(vw, vx + vw) - gx
            gh = min(vh, vy + vh) - gy
            found = vision.autocalibrate_live(
                lambda: vision.grab((gx, gy, gw, gh)), gw, gh,
                tries=8, delay=0.25)
            self.root.after(0, lambda: self._autocalibrate_done(found, gx, gy))

        threading.Thread(target=worker, daemon=True).start()

    def _autocalibrate_done(self, found, gx, gy):
        self._autocalibrate_running = False
        self.btn_auto.configure(state="normal", cursor="hand2", bg=self.btn_auto._base_bg, fg=self.btn_auto._base_fg)
        if not found:
            self._state("no board found — open the board and retry")
            debuglog.event("autocalibrate_failed", w=gx and gw or 0, h=gh)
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
        self._needs_align = True

    def _capture_board(self, refine: bool = False):
        rect = self.cfg.get("board_rect")
        if not rect:
            self._state("calibrate first")
            return None
        auto = bool(self.cfg.get("auto_align", True))
        x, y, w, h = rect
        if auto:
            pad = max(12, int(w * 0.12))
            grab_rect = (x - pad, y - pad, w + 2 * pad, h + 2 * pad)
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
            self._needs_align = False
            found = vision.autocalibrate(data, stride, grab_rect[2], grab_rect[3])
            if not found:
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
                rx = int(round(fx)) + grab_rect[0]
                ry = int(round(fy)) + grab_rect[1]
                rs = int(round(fside))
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
        MIN_TEMPLATES = 6
        best_tpl, best_flip, best_unknown = None, False, 99
        best_instances = {}
        best_missing = []
        best_side = None
        best_rank = None
        fail_reason = "no_templates"
        for flipped in (False, True):
            lstats: dict = {}
            tpl = vision.learn_templates(data, stride, rect, flipped, stats=lstats)
            if len(tpl) < MIN_TEMPLATES:
                if not tpl:
                    fail_reason = "empty_capture"
                else:
                    fail_reason = f"too_few_types ({len(tpl)})"
                continue
            missing = sorted(REQUIRED - set(tpl))
            grid, unknown = vision.read_grid(data, stride, rect, tpl, flipped)
            if not vision.grid_ok(grid):
                fail_reason = "invalid_grid"
                continue
            side = vision.start_position_side(grid)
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

        # save full set if complete
        if not best_missing:
            self.templates = best_tpl
            vision.save_json(TEMPLATES_PATH, best_tpl)
            self.cfg["flipped"] = best_flip
            self.var_flip.set(best_flip)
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
            return

        # partial: offer free-mode labelling for whatever pieces are visible
        free_keys = [k for k in best_tpl if k.startswith("free_")]
        if free_keys:
            self._learn_free_labels(best_tpl, free_keys, best_flip)
            return

        missing_txt = ", ".join(best_missing)
        self._state(f"learned {len(best_tpl)} pieces ({len(best_missing)} missing)")
        debuglog.event("learn_partial", templates=len(best_tpl),
                       missing=best_missing)
        messagebox.showwarning(
            "mango",
            f"Learned {len(best_tpl)} of 12 piece types.\n\n"
            f"Missing: {missing_txt}\n\n"
            "Those piece types won't be recognised until they appear on an "
            "unmoved starting square. You can re-run 'learn pieces' at move 0 "
            "to fill the gaps, or keep playing — the learned pieces already work.",
        )

    def _learn_free_labels(self, tpl: dict, free_keys: list[str], flipped: bool) -> None:
        """ask the user to label each free_<r>_<c> template with a real piece key."""
        from tkinter import simpledialog
        labelled: dict = {}
        order = sorted(free_keys)
        for key in order:
            r = int(key.split("_")[1])
            c = int(key.split("_")[2])
            sq = f"{chr(97 + c)}{8 - r}"
            prompt = (
                f"Pieza en {sq} (ej. wP, bN, wQ, bK):\n"
                f"Deja vacío para saltar."
            )
            label = simpledialog.askstring(
                "mango — aprender pieza", prompt, parent=self.root)
            if not label:
                continue
            label = label.strip()
            if len(label) < 2 or label[0] not in ("w", "b") or label[1].upper() not in "KQRBNP":
                messagebox.showwarning(
                    "mango", f"Etiqueta inválida: {label}. Usa wP, bN, etc.",
                    parent=self.root)
                continue
            labelled[label] = tpl[key]

        if not labelled:
            self._state("learn cancelado: sin etiquetas")
            return

        self.templates = labelled
        vision.save_json(TEMPLATES_PATH, labelled)
        self.cfg["flipped"] = flipped
        self.var_flip.set(flipped)
        my_side = "b" if flipped else "w"
        self.cfg["my_color"] = my_side
        self.var_myside.set(my_side)
        self._save_cfg()
        self._state(f"aprendidas {len(labelled)} piezas (modo libre), flipped={flipped}")
        debuglog.event("learn_free", templates=len(labelled), flipped=flipped)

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
        if unknown > 12:
            self._state(f"board unclear ({unknown} unk) — press learn pieces")
            if self.overlay:
                self.overlay.clear()
            debuglog.event("too_many_unknown", unknown=unknown)
            return
        # autocorrect turn: the side in check must be the side to move
        try:
            if vision.side_in_check(grid, "w") and self.turn != "w":
                self.turn = "w"
                debuglog.event("turn_corrected", to="w", reason="white_in_check")
            elif vision.side_in_check(grid, "b") and self.turn != "b":
                self.turn = "b"
                debuglog.event("turn_corrected", to="b", reason="black_in_check")
        except Exception:
            pass
        prev_placement = (
            vision.grid_to_placement(self.grid) if self.grid is not None else None
        )
        if prev_placement is not None and placement != prev_placement and unknown > 4:
            self._unclean_streak += 1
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
            self.btn_live.configure(text="start live")
            self._btn_set_kind(self.btn_live, "go")
            self.btn_live.configure(state="normal", cursor="hand2")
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
        self.btn_live.configure(text="stop live")
        self._btn_set_kind(self.btn_live, "stop")
        self.btn_live.configure(state="normal", cursor="hand2")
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
        # humanized auto-move: decide once per position, think, then click.
        # never let a humanize error kill the live loop.
        try:
            self._maybe_auto_play()
        except Exception as exc:
            debuglog.event("humanize_tick_error", error=str(exc))
        if self.overlay:
            self.overlay.show()
        self.root.after(int(self.cfg.get("poll_ms", 250)), self._tick)

    def _maybe_fix_drift(self) -> None:
        if not self.cfg.get("auto_align", True):
            return
        now = time.monotonic()
        if now - self._last_drift_check < 15.0:
            return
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

    def _human_ctx(self) -> dict:
        ctx = {
            "ply": 0,
            "move_number": 1,
            "turn": self.turn,
            "rating": self._rating(),
        }
        try:
            parts = (self.last_fen or "").split()
            if len(parts) >= 6:
                ctx["turn"] = parts[1]
                ctx["move_number"] = int(parts[5])
                ctx["halfmove"] = int(parts[4])
                ctx["ply"] = (int(parts[5]) - 1) * 2 + (0 if parts[1] == "w" else 1)
        except Exception:
            pass
        return ctx

    def _human_uci(self) -> str | None:
        """calcula la jugada humana (con errores posibles) sin ejecutarla.

        solo si es mi turno y humanize esta activo. devuelve el uci elegido
        por el humanizer, que puede ser mejor, drift, softmax o blunder.
        """
        if not self._humanize_on():
            return None
        if self.cfg.get("only_my_turn", True) and self.cfg.get("my_color", "w") != self.turn:
            return None
        cands = self._human_candidates()
        if not cands:
            return None
        ctx = self._human_ctx()
        try:
            parts = (self.last_fen or "").split()
            ctx["ply"] = (int(parts[5]) - 1) * 2 + (0 if parts[1] == "w" else 1)
        except Exception:
            pass
        uci, _info = self.humanizer.pick(cands, ctx)
        self.humanizer._last_pick_info = _info
        return uci

    def _render_lines(self) -> None:
        my_turn = not (self.cfg.get("only_my_turn", True) and self.turn != self.cfg.get("my_color", "w"))
        best = self._best_uci() if my_turn else None
        try:
            human = self._human_uci() if my_turn else None
        except Exception:
            human = None
        if best:
            self.lbl_best.configure(text=f"best: {format_move(best)}")
            if human and human != best:
                self.lbl_best.configure(text=f"best: {format_move(best)}   humano: {format_move(human)}")
            first = self.lines.get(1)
            if first and first.get("score"):
                self.lbl_eval.configure(text=format_score(first["score"], self.turn))
        else:
            self.lbl_best.configure(text="best: --")
        self.lines_box.configure(state="normal")
        self.lines_box.delete("1.0", "end")
        if my_turn:
            for key in sorted(self.lines):
                entry = self.lines[key]
                pv = entry.get("pv") or []
                mv = format_move(pv[0] if pv else None)
                sc = format_score(entry.get("score"), self.turn)
                self.lines_box.insert("end", f"{key}. {mv:8} {sc}\n")
            if human and human != best:
                self.lines_box.insert("end", f"H. {format_move(human)}  (sugerencia humana, puede ser error)\n")
        else:
            self.lines_box.insert("end", "espera tu turno\n")
        self.lines_box.configure(state="disabled")
        self._update_meta()
        self._redraw()

    def _redraw(self) -> None:
        if not self.overlay or not self.grid:
            return
        if self.cfg.get("only_my_turn", True) and self.turn != self.cfg.get("my_color", "w"):
            self.overlay.clear()
            return
        best = self._best_uci()
        try:
            human = self._human_uci()
        except Exception:
            human = None

        now = time.monotonic()
        show_human_arrow = False
        if human and human != best:
            if now < self._arrow_show_until:
                show_human_arrow = True
            elif self.humanizer.arrow_timing(int(now * 1000)):
                # flecha visible 2.2-4.2s, luego desaparece por un rato
                self._arrow_show_until = now + self.humanizer.rng.uniform(2.2, 4.2)
                show_human_arrow = True

        moves: list[str] = []
        if best:
            moves.append(best)
        if show_human_arrow:
            moves.append(human)
        if moves:
            self.overlay.draw(moves)
        else:
            self.overlay.clear()

    def _update_meta(self) -> None:
        parts = []
        if self.grid:
            pc = sum(1 for row in self.grid for p in row if p)
            parts.append(f"piezas={pc}")
        parts.append(f"d={int(self.cfg.get('depth', 14))}")
        if self._humanize_on():
            parts.append(f"hum={self._rating()}")
        self.lbl_meta.configure(text=" | ".join(parts))

    def _state(self, text: str) -> None:
        try:
            self.lbl_state.configure(text=text)
        except Exception:
            pass

    def _clear_pending_play(self) -> None:
        self._pending_play = None
        self._pending_fen = ""

    def _maybe_auto_play(self) -> None:
        if not self._humanize_on():
            return
        if not self._auto_move_on():
            return
        if not self.last_fen or not self.grid:
            return
        fen = self.last_fen
        if self._pending_play is None or self._pending_fen != fen:
            candidates = self._human_candidates()
            if not candidates:
                return
            ctx = self._human_ctx()
            try:
                parts = fen.split()
                ctx["ply"] = (int(parts[5]) - 1) * 2 + (0 if parts[1] == "w" else 1)
            except Exception:
                pass
            uci, info = self.humanizer.pick(candidates, ctx)
            self._pending_play = {"uci": uci, "info": info}
            self._pending_fen = fen
            self.humanizer._last_pick_info = info
            think = self.humanizer.think_seconds(ctx, spread_cp=self._eval_spread(),
                                                 forced=(info.get("branch") in ("mate", "lost", "forced")))
            self._pending_play["think"] = think
            self._pending_play["ts"] = time.monotonic()
            self._pending_play["done"] = False
            self._state(f"thinking {think:.1f}s")
            debuglog.event("human_pick", fen=fen, uci=uci, branch=info.get("branch"),
                           loss=info.get("loss_cp"), think=think)
            return

        play = self._pending_play
        if play["done"]:
            return
        if time.monotonic() - play["ts"] < play["think"]:
            return
        uci = play["uci"]
        if len(uci) < 4:
            self._complete_auto_play()
            return
        if not self.overlay:
            self._complete_auto_play()
            return
        sq = min(self.overlay.rect[2], self.overlay.rect[3]) / 8.0
        p0 = self.overlay._xy(uci[0:2])
        p1 = self.overlay._xy(uci[2:4])
        origin = (self.overlay.rect[0] + p0[0], self.overlay.rect[1] + p0[1])
        dest = (self.overlay.rect[0] + p1[0], self.overlay.rect[1] + p1[1])
        path = self.humanizer.mouse_path_with_timing(int(origin[0]), int(origin[1]),
                                                     int(dest[0]), int(dest[1]))
        if self.humanizer.rng.random() < 0.20:
            path = self.humanizer.hesitation_path(
                (self.overlay.rect[0] + self.overlay.rect[2] / 2,
                 self.overlay.rect[1] + self.overlay.rect[3] / 2),
                origin, dest, sq)
        self._click_path(path, dest)
        # promoción: si el UCI tiene 5 chars, clic en la pieza de promoción
        if len(uci) == 5:
            promo = uci[4]
            click_promotion(uci[2:4], promo, self.overlay.rect, self.overlay.flipped)
        play["done"] = True
        self.last_auto_uci = uci
        self.last_auto_ts = time.monotonic()
        self._state(f"played {format_move(uci)}")
        debuglog.event("human_play", uci=uci)

    def _eval_spread(self) -> int:
        vals = []
        for e in self.lines.values():
            s = e.get("score")
            if s:
                vals.append(int(s.get("val", 0)))
        if len(vals) < 2:
            return 0
        return max(vals) - min(vals)

    def _click_path(self, path: list, dest: tuple[int, int]) -> None:
        if not path:
            return
        self._click_path_idx = 0
        self._click_path_list = path
        self._click_path_dest = dest
        self._click_path_step()

    def _click_path_step(self) -> None:
        if not hasattr(self, "_click_path_idx"):
            return
        if self._click_path_idx >= len(self._click_path_list):
            # finished moving, click destination
            x, y = self._click_path_dest
            click_screen(int(x), int(y))
            play = self._pending_play
            if play:
                play["done"] = True
            self.last_auto_uci = play["uci"] if play else ""
            self.last_auto_ts = time.monotonic()
            self._state(f"played {format_move(self.last_auto_uci)}")
            debuglog.event("human_play", uci=self.last_auto_uci)
            self._click_path_idx = None
            return
        pt = self._click_path_list[self._click_path_idx]
        x, y = pt[0], pt[1]
        if self._click_path_idx == 0:
            click_screen(x, y)
        else:
            ctypes.windll.user32.SetCursorPos(int(x), int(y))
        delay_ms = pt[2] if len(pt) > 2 else 12
        self._click_path_idx += 1
        self.root.after(max(1, delay_ms), self._click_path_step)

    def _complete_auto_play(self) -> None:
        play = self._pending_play
        if play:
            play["done"] = True
        self._state("ready")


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
    "auto_align": True,
    "humanize": True,
    "human_rating": 1800,
}


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
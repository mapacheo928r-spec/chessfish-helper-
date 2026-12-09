#!/usr/bin/env python3
# mango_chess_window.py
# floating always-on-top stockfish window for manual FEN analysis.
# deps: python 3.10+ (stdlib). stockfish engine binary.

from __future__ import annotations

import os
import queue
import re
import subprocess
import threading
import tkinter as tk
from tkinter import filedialog, font as tkfont

APP_TITLE = "mango chess"
DEFAULT_DEPTH = 18
DEFAULT_MULTIPV = 3
POLL_MS = 150
CLIPBOARD_MS = 1000
FEN_RE = re.compile(
    r"^\s*([rnbqkpRNBQKP1-8]+/){7}[rnbqkpRNBQKP1-8]+\s+[wb]\s+(?:-|K?Q?k?q?)\s+(?:-|[a-h][36])(?:\s+\d+\s+\d+)?\s*$"
)


def normalize_fen(raw: str) -> str | None:
    fen = raw.strip().strip('"').strip("'")
    if not fen:
        return None
    if not FEN_RE.match(fen):
        if re.match(r"^\s*([rnbqkpRNBQKP1-8]+/){7}[rnbqkpRNBQKP1-8]+\s*$", fen):
            fen = fen.strip() + " w - - 0 1"
        else:
            return None
    parts = fen.split()
    if len(parts) == 4:
        parts += ["0", "1"]
    elif len(parts) == 5:
        parts += ["1"]
    elif len(parts) < 4:
        return None
    return " ".join(parts[:6])


def score_to_white(score: dict | None, turn: str) -> dict | None:
    if not score:
        return None
    sign = -1 if turn == "b" else 1
    return {"kind": score["kind"], "val": score["val"] * sign}


def format_score(score: dict | None) -> str:
    if not score:
        return "--"
    if score["kind"] == "cp":
        value = score["val"] / 100.0
        return f"+{value:.2f}" if value >= 0 else f"{value:.2f}"
    if score["kind"] == "mate":
        return f"M{score['val']}" if score["val"] > 0 else f"-M{abs(score['val'])}"
    return "--"


def eval_percent(white_score: dict | None) -> float:
    if not white_score:
        return 50.0
    if white_score["kind"] == "mate":
        return 100.0 if white_score["val"] > 0 else 0.0
    cp = max(-1000, min(1000, white_score["val"]))
    import math

    return 50.0 + 50.0 * (2.0 / (1.0 + math.exp(-0.004 * cp)) - 1.0)


def format_move(uci: str | None) -> str:
    if not uci or len(uci) < 4:
        return uci or "--"
    promo = f"={uci[4].upper()}" if len(uci) > 4 else ""
    return f"{uci[0:2]}-{uci[2:4]}{promo}"


class UciEngine:
    def __init__(self, path: str, on_line):
        self.path = path
        self.on_line = on_line
        self.proc: subprocess.Popen[str] | None = None
        self.reader: threading.Thread | None = None
        self.lock = threading.Lock()
        self.alive = False

    def start(self) -> None:
        creationflags = 0
        startupinfo = None
        if os.name == "nt":
            creationflags = subprocess.CREATE_NO_WINDOW
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        self.proc = subprocess.Popen(
            [self.path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            creationflags=creationflags,
            startupinfo=startupinfo,
        )
        self.alive = True
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()
        self.send("uci")

    def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            for line in self.proc.stdout:
                line = line.rstrip("\r\n")
                if line:
                    self.on_line(line)
        except Exception as exc:
            self.on_line(f"__error__ {exc}")
        finally:
            self.alive = False
            self.on_line("__exit__")

    def send(self, cmd: str) -> None:
        with self.lock:
            if not self.proc or not self.proc.stdin or self.proc.poll() is not None:
                return
            try:
                self.proc.stdin.write(cmd + "\n")
                self.proc.stdin.flush()
            except Exception as exc:
                self.on_line(f"__error__ {exc}")

    def stop_search(self) -> None:
        self.send("stop")

    def analyze(self, fen: str, depth: int, multipv: int) -> None:
        self.send("stop")
        self.send(f"setoption name MultiPV value {multipv}")
        self.send(f"position fen {fen}")
        self.send(f"go depth {depth}")

    def quit(self) -> None:
        self.alive = False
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


class MangoApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("420x560+80+80")
        self.root.minsize(380, 460)
        self.root.configure(bg="#171714")
        self.root.attributes("-topmost", True)

        self.engine: UciEngine | None = None
        self.engine_ready = False
        self.searching = False
        self.pending_fen: str | None = None
        self.lines: dict[int, dict] = {}
        self.last_fen = ""
        self.last_clip = ""
        self.msg_queue: queue.Queue[str] = queue.Queue()

        self.engine_path = tk.StringVar(value="")
        self.depth_var = tk.IntVar(value=DEFAULT_DEPTH)
        self.multipv_var = tk.IntVar(value=DEFAULT_MULTIPV)
        self.auto_clip_var = tk.BooleanVar(value=False)
        self.topmost_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="load stockfish")
        self.eval_var = tk.StringVar(value="--")
        self.best_var = tk.StringVar(value="best: --")
        self.meta_var = tk.StringVar(value="waiting for fen")

        self._build_ui()
        self.root.after(POLL_MS, self._drain_queue)
        self.root.after(CLIPBOARD_MS, self._clipboard_tick)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_ui(self) -> None:
        bg = "#171714"
        panel = "#1d1d19"
        fg = "#eceae5"
        muted = "#999999"
        accent = "#9fd39f"
        border = "#34342f"

        mono = tkfont.Font(family="Consolas", size=10)
        mono_b = tkfont.Font(family="Consolas", size=11, weight="bold")
        mono_big = tkfont.Font(family="Consolas", size=20, weight="bold")

        top = tk.Frame(self.root, bg=panel, highlightbackground=border, highlightthickness=1)
        top.pack(fill="x", padx=10, pady=(10, 6))

        tk.Label(top, text="mango chess", bg=panel, fg=accent, font=mono_b).pack(side="left", padx=10, pady=8)
        tk.Checkbutton(
            top, text="topmost", variable=self.topmost_var, command=self._toggle_topmost,
            bg=panel, fg=fg, selectcolor="#23231f", activebackground=panel, activeforeground=fg,
            font=mono, highlightthickness=0, bd=0
        ).pack(side="right", padx=10)

        path_row = tk.Frame(self.root, bg=bg)
        path_row.pack(fill="x", padx=10, pady=(0, 6))
        self.path_entry = tk.Entry(path_row, textvariable=self.engine_path, bg="#111110", fg=fg, insertbackground=fg,
                                   relief="flat", font=mono, highlightbackground=border, highlightthickness=1)
        self.path_entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 6))
        tk.Button(path_row, text="stockfish...", command=self.pick_engine, bg="#23231f", fg=fg,
                  activebackground="#2a2a25", activeforeground=fg, relief="flat", font=mono, padx=8).pack(side="right")
        tk.Button(path_row, text="start", command=self.start_engine, bg="#263326", fg="#dff0df",
                  activebackground="#2d3f2d", activeforeground="#dff0df", relief="flat", font=mono, padx=8).pack(side="right", padx=(0, 6))

        eval_row = tk.Frame(self.root, bg=bg)
        eval_row.pack(fill="x", padx=10, pady=(0, 2))
        self.eval_canvas = tk.Canvas(eval_row, height=14, bg="#2b2b27", highlightthickness=1, highlightbackground=border)
        self.eval_canvas.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.eval_fill = self.eval_canvas.create_rectangle(0, 0, 0, 20, fill="#f0efe8", outline="")
        tk.Label(eval_row, textvariable=self.eval_var, bg=bg, fg=fg, font=mono_big, width=7, anchor="e").pack(side="right")

        tk.Label(self.root, textvariable=self.status_var, bg=bg, fg=muted, font=mono, anchor="w").pack(fill="x", padx=12)
        tk.Label(self.root, textvariable=self.best_var, bg=bg, fg=accent, font=mono_b, anchor="w").pack(fill="x", padx=12, pady=(2, 0))
        tk.Label(self.root, textvariable=self.meta_var, bg=bg, fg=muted, font=mono, anchor="w").pack(fill="x", padx=12, pady=(0, 6))

        lines_frame = tk.Frame(self.root, bg="#1b1b18", highlightbackground=border, highlightthickness=1)
        lines_frame.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        self.lines_text = tk.Text(lines_frame, bg="#1b1b18", fg="#d2d2ca", insertbackground=fg, relief="flat",
                                  font=mono, wrap="word", height=10, padx=8, pady=8)
        self.lines_text.pack(fill="both", expand=True)
        self.lines_text.configure(state="disabled")

        controls = tk.Frame(self.root, bg=bg)
        controls.pack(fill="x", padx=10, pady=(0, 6))
        self._slider(controls, "depth", self.depth_var, 4, 30).pack(side="left", fill="x", expand=True, padx=(0, 6))
        self._slider(controls, "lines", self.multipv_var, 1, 5).pack(side="left", fill="x", expand=True)

        fen_label = tk.Frame(self.root, bg=bg)
        fen_label.pack(fill="x", padx=10)
        tk.Label(fen_label, text="fen", bg=bg, fg=muted, font=mono).pack(side="left")
        tk.Checkbutton(
            fen_label, text="auto clipboard", variable=self.auto_clip_var,
            bg=bg, fg=fg, selectcolor="#23231f", activebackground=bg, activeforeground=fg,
            font=mono, highlightthickness=0, bd=0
        ).pack(side="right")

        self.fen_entry = tk.Entry(self.root, bg="#111110", fg=fg, insertbackground=fg, relief="flat", font=mono,
                                  highlightbackground=border, highlightthickness=1)
        self.fen_entry.pack(fill="x", padx=10, pady=(2, 8), ipady=6)

        actions = tk.Frame(self.root, bg=bg)
        actions.pack(fill="x", padx=10, pady=(0, 10))
        tk.Button(actions, text="paste fen", command=self.paste_fen, bg="#23231f", fg=fg,
                  activebackground="#2a2a25", activeforeground=fg, relief="flat", font=mono, padx=8).pack(side="left", padx=(0, 6))
        tk.Button(actions, text="analyze", command=self.analyze_current, bg="#263326", fg="#dff0df",
                  activebackground="#2d3f2d", activeforeground="#dff0df", relief="flat", font=mono, padx=8).pack(side="left", padx=(0, 6))
        tk.Button(actions, text="copy best", command=self.copy_best, bg="#23231f", fg=fg,
                  activebackground="#2a2a25", activeforeground=fg, relief="flat", font=mono, padx=8).pack(side="left", padx=(0, 6))
        tk.Button(actions, text="stop", command=self.stop_search, bg="#23231f", fg=fg,
                  activebackground="#2a2a25", activeforeground=fg, relief="flat", font=mono, padx=8).pack(side="left")

        self.eval_canvas.bind("<Configure>", lambda _e: self._draw_eval(50.0))

    def _slider(self, parent, label, var, from_, to):
        frame = tk.Frame(parent, bg="#1b1b18", highlightbackground="#34342f", highlightthickness=1)
        head = tk.Frame(frame, bg="#1b1b18")
        head.pack(fill="x", padx=8, pady=(6, 0))
        tk.Label(head, text=label, bg="#1b1b18", fg="#999999", font=("Consolas", 9)).pack(side="left")
        val = tk.Label(head, text=str(var.get()), bg="#1b1b18", fg="#eceae5", font=("Consolas", 9, "bold"))
        val.pack(side="right")

        def on_change(v):
            i = int(float(v))
            var.set(i)
            val.configure(text=str(i))

        tk.Scale(frame, from_=from_, to=to, orient="horizontal", variable=var, command=on_change,
                 showvalue=False, bg="#1b1b18", fg="#eceae5", troughcolor="#2b2b27", highlightthickness=0,
                 activebackground="#9fd39f", bd=0, sliderrelief="flat").pack(fill="x", padx=8, pady=(0, 6))
        return frame

    def _toggle_topmost(self) -> None:
        self.root.attributes("-topmost", bool(self.topmost_var.get()))

    def _draw_eval(self, percent: float) -> None:
        c = self.eval_canvas
        w = max(1, c.winfo_width())
        h = max(1, c.winfo_height())
        fill_w = int(w * max(0.0, min(100.0, percent)) / 100.0)
        c.coords(self.eval_fill, 0, 0, fill_w, h)

    def pick_engine(self) -> None:
        path = filedialog.askopenfilename(
            title="select stockfish executable",
            filetypes=[("executables", "*.exe"), ("all files", "*.*")],
        )
        if path:
            self.engine_path.set(path)

    def start_engine(self) -> None:
        path = self.engine_path.get().strip().strip('"')
        if not path or not os.path.isfile(path):
            self.status_var.set("stockfish path invalid")
            return
        self.stop_engine()
        self.status_var.set("starting engine")
        try:
            self.engine = UciEngine(path, self.msg_queue.put)
            self.engine.start()
        except Exception as exc:
            self.status_var.set(f"engine start failed: {exc}")
            self.engine = None

    def stop_engine(self) -> None:
        if self.engine:
            try:
                self.engine.quit()
            except Exception:
                pass
        self.engine = None
        self.engine_ready = False
        self.searching = False

    def paste_fen(self) -> None:
        try:
            raw = self.root.clipboard_get()
        except Exception:
            self.status_var.set("clipboard empty")
            return
        fen = normalize_fen(raw)
        if not fen:
            self.status_var.set("clipboard is not fen")
            return
        self.fen_entry.delete(0, "end")
        self.fen_entry.insert(0, fen)
        self.analyze_current()

    def analyze_current(self) -> None:
        fen = normalize_fen(self.fen_entry.get())
        if not fen:
            self.status_var.set("invalid fen")
            return
        self.fen_entry.delete(0, "end")
        self.fen_entry.insert(0, fen)
        self._request_analysis(fen)

    def _request_analysis(self, fen: str) -> None:
        if not self.engine or not self.engine_ready:
            self.status_var.set("engine not ready")
            return
        self.last_fen = fen
        self.lines.clear()
        if self.searching:
            self.pending_fen = fen
            self.engine.stop_search()
            self.status_var.set("restarting search")
            return
        self.searching = True
        self.pending_fen = None
        self.status_var.set("analyzing")
        self.engine.analyze(fen, max(4, min(30, self.depth_var.get())), max(1, min(5, self.multipv_var.get())))

    def stop_search(self) -> None:
        if self.engine:
            self.engine.stop_search()
            self.status_var.set("stopped")

    def copy_best(self) -> None:
        entries = sorted(self.lines.items())
        best = entries[0][1]["pv"][0] if entries and entries[0][1].get("pv") else None
        if not best:
            self.status_var.set("no best move")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(best)
        self.status_var.set(f"copied {best}")

    def _clipboard_tick(self) -> None:
        if self.auto_clip_var.get():
            try:
                raw = self.root.clipboard_get()
            except Exception:
                raw = ""
            fen = normalize_fen(raw) if raw else None
            if fen and fen != self.last_clip:
                self.last_clip = fen
                self.fen_entry.delete(0, "end")
                self.fen_entry.insert(0, fen)
                self._request_analysis(fen)
        self.root.after(CLIPBOARD_MS, self._clipboard_tick)

    def _drain_queue(self) -> None:
        try:
            while True:
                line = self.msg_queue.get_nowait()
                self._handle_engine_line(line)
        except queue.Empty:
            pass
        self.root.after(POLL_MS, self._drain_queue)

    def _handle_engine_line(self, line: str) -> None:
        if line == "__exit__":
            self.engine_ready = False
            self.searching = False
            self.status_var.set("engine exited")
            return
        if line.startswith("__error__ "):
            self.status_var.set(line.replace("__error__ ", "error: ", 1)[:120])
            return
        if line == "uciok":
            self.engine.send("setoption name Threads value 1")
            self.engine.send("setoption name Hash value 64")
            self.engine.send("isready")
            return
        if line == "readyok":
            self.engine_ready = True
            self.status_var.set("ready")
            self.engine.send("ucinewgame")
            return
        if line.startswith("info "):
            self._handle_info(line)
            return
        if line.startswith("bestmove "):
            self._handle_bestmove(line)

    def _handle_info(self, line: str) -> None:
        parts = line.split()
        info: dict = {"depth": 0, "multipv": 1, "score": None, "pv": []}
        i = 1
        while i < len(parts):
            tok = parts[i]
            if tok == "depth" and i + 1 < len(parts):
                try:
                    info["depth"] = int(parts[i + 1])
                except ValueError:
                    pass
                i += 2
            elif tok == "multipv" and i + 1 < len(parts):
                try:
                    info["multipv"] = int(parts[i + 1])
                except ValueError:
                    pass
                i += 2
            elif tok == "score" and i + 2 < len(parts):
                kind = parts[i + 1]
                try:
                    val = int(parts[i + 2])
                except ValueError:
                    val = 0
                info["score"] = {"kind": kind, "val": val}
                i += 3
            elif tok == "pv":
                info["pv"] = parts[i + 1 :]
                break
            else:
                i += 1
        if not info["pv"] or not info["score"]:
            return
        self.lines[info["multipv"]] = info
        self._render_lines()

    def _handle_bestmove(self, line: str) -> None:
        parts = line.split()
        best = parts[1] if len(parts) > 1 and parts[1] != "(none)" else None
        self.searching = False
        if self.pending_fen:
            fen = self.pending_fen
            self.pending_fen = None
            self._request_analysis(fen)
            return
        if best and 1 not in self.lines:
            self.lines[1] = {"depth": 0, "multipv": 1, "score": None, "pv": [best]}
        self.status_var.set(f"ready | best {best}" if best else "ready | no move")
        self._render_lines()

    def _render_lines(self) -> None:
        fen = normalize_fen(self.fen_entry.get()) or self.last_fen
        turn = fen.split()[1] if fen else "w"
        entries = [self.lines[k] for k in sorted(self.lines.keys()) if self.lines[k].get("pv")]
        if not entries:
            return
        best = entries[0]
        white = score_to_white(best.get("score"), turn)
        self.eval_var.set(format_score(white))
        self._draw_eval(eval_percent(white))
        best_uci = best["pv"][0]
        self.best_var.set(f"best: {format_move(best_uci)}  ({best_uci})")
        self.meta_var.set(f"depth {best.get('depth', 0)} | turn {turn} | multipv {self.multipv_var.get()}")

        lines = []
        for idx, entry in enumerate(entries[: max(1, self.multipv_var.get())], start=1):
            sw = score_to_white(entry.get("score"), turn)
            pv = " ".join(format_move(m) for m in entry.get("pv", [])[:8])
            lines.append(f"{idx}. {format_score(sw):>7}  {pv}")

        self.lines_text.configure(state="normal")
        self.lines_text.delete("1.0", "end")
        self.lines_text.insert("1.0", "\n".join(lines))
        self.lines_text.configure(state="disabled")

    def on_close(self) -> None:
        self.stop_engine()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    MangoApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

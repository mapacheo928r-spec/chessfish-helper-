# mango chess

local chess assistant package. no cloud engine required for the desktop/web-local modes.

## what's inside

| path | what | needs extension |
|---|---|---|
| `screen/` | **floating Windows screen overlay**: reads board pixels, draws best-move arrows on top | no |
| `web-panel/` | local web panel + bookmarklet FEN grabber | no |
| `desktop/mango_chess_window.py` | always-on-top tkinter FEN window | no |
| `userscript/mango-chess.user.js` | Tampermonkey/Violentmonkey in-page overlay | yes |
| `extension/` | unpacked MV3 extension in-page overlay | yes (unpacked) |

## debug logging

every run writes a structured event log next to the screen module:
`screen/debug-log-YYYYMMDD.jsonl` (one json object per line, session-tagged,
rotated daily, old files auto-pruned after 14 days). events cover reads
(`bad_read`, `unclean_wait`, `resync`, `board_commit`, `read_summary`
with per-square score/margin stats), engine lifecycle
(`engine_start`, `engine_exit`, `engine_bestmove`, `analyze_start`), arrows
(`arrows_drawn`, `arrows_blocked`, `arrows_none`) and auto-move
(`auto_click`, `auto_click_failed`). the `log` button in the panel opens the
folder. if something misbehaves, send the matching day's log file (or paste
the relevant lines) and the exact arrow/squares — that lets the app be
fine-tuned from real data instead of guesses. disable with `"logging": false`
in `screen/config.json`.

## recommended when you don't want extensions: screen overlay

reads the board from screen pixels (GDI capture), classifies pieces by learned templates, tracks moves, runs local Stockfish, draws arrows in a click-through always-on-top window over the board.

```powershell
cd C:\Users\PAPIOCELL\mango-chess
.\run-screen-overlay.bat
```

or:

```powershell
cd C:\Users\PAPIOCELL\mango-chess\screen
python .\overlay.py
```

setup:
1. download Stockfish exe: https://stockfishchess.org/download/ (pick the build for your CPU, e.g. `avx2`).
2. in mango overlay: `...` -> select `stockfish-windows-x86-64-avx2.exe` -> `start`.
3. open chess.com (or any chess board) with the board at the **standard starting position**.
4. `auto`: finds the board by itself (no dragging). use this first — it is the recommended path.
5. `calibrate`: drag a box around the board. only needed if `auto` can't see the board (unusual layout). the box is auto-corrected to the real grid on the first capture either way.
6. `learn pieces`: captures the start position and learns piece templates from it.
7. set `w`/`b` to your side. picking `b` also flips the board (chess.com shows your own pieces at the bottom). keep `my turn` on. turn `auto` on only if you want the app to click the best move.
8. `start live`: overlay reads screen, tracks moves, draws best-move arrow, and auto-clicks on your turn when `auto` is enabled.

controls:
- `flipped`: board shown from black side. it follows the `w`/`b` selector — set your side and leave this alone.
- `arrows`: toggle overlay arrows.
- `my turn`: only show/play when it's your configured side to move.
- `auto`: click the best move on screen (`SetCursorPos` + mouse events). keep chess.com drag/click legal mode compatible.
- `w/b`: your side. `b` flips the read and sets you as black in one step.
- `reset position`: clears tracked state if vision drifts.
- `scan once`: single read/analyze.

limits:
- works best on standard 2D piece themes with clear contrast. exotic 3D themes can need re-learning.
- **playing black** needs the board flipped, because chess.com always shows your own pieces at the bottom. the app now derives this itself: at the start position it checks which colour sits on the bottom two rows, and flips the read if it is black (`white sits at the bottom` is the only correct orientation). a mirrored start position is still a *legal* board — one king per side, eight pawns, no pawn on the back rank — so the old validity check accepted it and the app kept `flipped=false`, read your black pieces as white and then waited for the opponent's turn all game. `picking w/b` now sets the orientation too, and a stale `my_color=b` with `flipped=false` is normalised at startup.
- the board is located from its **nine-line grid signature** — a board is the only thing on a page with nine evenly spaced lines running edge to edge. this is why `auto` is reliable and why a rect that is a fraction of a square off is rejected instead of silently accepted: the old periodic checkerboard score could not tell a correct rect from one shifted by a third of a square, which is exactly the ~9% stretch that made whole ranks read as empty.
- while live, if reads start failing the app re-locates the board itself (at most every 15 s) and reports `board recentred`. a jump larger than 12% of the board side is refused (`drift_rejected`) so it can never walk the overlay onto a chat column.
- every position is validated before it reaches the engine: a FEN with the wrong number of pawns/kings, more than 32 pieces, a pawn on the back rank, or the side not to move in check is refused and the status line says `board unreadable (…) — press learn pieces`. stockfish exits with code 1 on such positions, which used to kill the engine mid-game.
- unreadable squares become blockers for the engine, and those blockers are counted against the piece limits and the 32-piece cap. near the opening there is no spare capacity, so a doubtful square simply stays empty — the legality gate still refuses every arrow whose path crosses it. the first version always used pawns, so two doubtful squares on the second rank turned the start position into ten black pawns and stockfish exited on every read.
- if the engine process dies it restarts automatically (forever, with backoff while live), and the watchdog restarts it if the handle is gone — `engine exited — restarting (n)` in the status line.
- piece colour is decided by **chroma**, not brightness: chess.com's squares are green (saturation 28–67) while both piece sets are neutral (0–4), and the piece's body colour is the modal colour of its mask. the old brightness vote read a whole rank of white pawns as black, because on a light square a white piece is only ~20 levels brighter than the board while its outline is ~40 darker.
- pieces are matched by **silhouette overlap**, not by signed luminance. the same piece on a light and on a dark square has a near-identical silhouette (measured IoU 0.94) but an inverted luminance vector, which is why white pieces on light squares used to match nothing.
- move tracking is vision-based; on promotions/castling edge cases, hit `learn pieces` again from a known position or `reset position`.
- arrows are only drawn for moves that are legal on the board the app sees (color, move shape, no blocked path). if the engine's suggestions are all blocked, the status line shows `suggestions blocked by visible board — reset position?` — press `reset position` and re-check the board is calibrated.
- a square the scanner cannot name is treated as **occupied, not empty**: the engine sees a blocker there and every move whose path crosses it is refused. this is what stops arrows from passing through a piece that failed to read.
- if a read contains unclassified squares the app waits for a clean read instead of guessing, so pieces can't silently disappear from (or ghosts appear in) the position.
- piece classification is margin-gated: when two templates score nearly the same (e.g. K vs Q on busy themes) the square is marked unknown instead of guessed. if the meta line shows `weak` (lowest match margin < 0.10) or `N unk`, press `learn pieces` again from the starting position — the templates were likely captured under a different theme/contrast.
- auto-move is blind screen clicking: it assumes the calibrated board is still in place and chess.com accepts click-click moves. if the board moves/resizes, press `auto` again.
- chess.com detects assistance. account action is on you.

## web panel (no extension, manual/bookmarklet FEN)

```powershell
cd .\web-panel
python .\server.py
```

open `http://127.0.0.1:8765`. get FEN via bookmarklet `web-panel/bookmarklet.txt` or console `copy(document.querySelector('wc-chess-board').game.getFEN())`.

## desktop floating window (no extension, FEN)

```powershell
cd .\desktop
python .\mango_chess_window.py
```

paste FEN or enable auto clipboard.

## userscript (extension required)

install Tampermonkey/Violentmonkey, paste `userscript/mango-chess.user.js`.

## unpacked extension

`chrome://extensions` -> Developer mode -> Load unpacked -> select `extension/`.

## notes

- DOM FEN fallback can miss castling/en passant/clocks; game API FEN is preferred.
- stockfish.js 10.0.2 is used for browser modes; screen/desktop modes use your local stockfish binary.
- CSP can block workers/fetches on chess.com pages; desktop and localhost web panel avoid page CSP.

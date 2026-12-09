"""humanize: turn a perfect engine pick into a rated human one.

standalone module. imports nothing from overlay/vision and writes nothing.
import it, or run it to check itself:

    python humanize.py --sim 400 --rating 1800

three knobs, one object:

  pick()          choose a move from a multi-pv candidate pool, with a
                  per-rating top-1 rate, an error curve and a tilt state
  think_seconds() lognormal think time scaled by position complexity
  mouse_path()    bezier cursor path instead of a teleport

candidate contract: [(uci, cp), ...] with cp in centipawns from the MOVER's
point of view, mates as +-30000. that is exactly what stockfish emits in an
`info ... score cp N` line, and what overlay.parse_info keeps in
`score["val"]` before display flips it. sort order does not matter.

known bound: the module can only pick from the pool it is handed. achievable
acpl is capped by the candidate spread, so `Profile.acpl` is a target that
holds for a normal multipv-5 middlegame pool (mean gap ~60cp). a tight pool
produces a lower measured acpl, never a higher one.
"""

from __future__ import annotations

import argparse
import math
import random
import statistics
from dataclasses import dataclass

MATE = 30000             # mates are encoded as +-MATE in the cp field
MATE_LOCK = int(MATE * 0.67)  # |cp| at or above this is a forced mate: never toy with it
LOST_EVAL = -400         # already lost: extra errors look staged, not human
BLUNDER_LO = 150         # >= this loss is a howler, handled by its own draw
BLUNDER_HI = 500         # above this the pool pick is nonsense, not a mistake
THINK_BIAS = 1.45        # measured median inflation of the lognormal pool; see think_seconds

DEFAULT_CTX = {"ply": 0, "phase": "middlegame", "eval": 0}


@dataclass(frozen=True)
class Profile:
    """targets for one rating band.

    top1     P(play the engine's first choice) on a middlegame move
    acpl     target average centipawn loss, pool-relative (see module docstring)
    tau      softmax temperature over the non-best candidates, cp
    blunder  P(>=150cp error) per move. softmax picks are capped below the
             blunder threshold, so this is the whole of the howler rate.
    think_s  median think time, seconds
    sigma    lognormal sigma on think time
    """

    rating: int
    top1: float
    acpl: float
    tau: float
    blunder: float
    think_s: float
    sigma: float


PROFILES = {
    1200: Profile(1200, 0.30, 44.0, 250.0, 0.060, 6.5, 0.62),
    1500: Profile(1500, 0.42, 34.0, 180.0, 0.047, 5.0, 0.58),
    1800: Profile(1800, 0.53, 28.0, 120.0, 0.040, 4.0, 0.55),
    2000: Profile(2000, 0.61, 18.0, 95.0, 0.021, 3.2, 0.52),
    2200: Profile(2200, 0.69, 14.0, 75.0, 0.012, 2.6, 0.48),
    2400: Profile(2400, 0.76, 9.0, 55.0, 0.005, 2.2, 0.45),
}


def profile_for(rating: int) -> Profile:
    """nearest band. no interpolation: the curve is not smooth in reality."""
    return PROFILES[min(PROFILES, key=lambda r: abs(r - int(rating)))]


class Humanizer:
    """stateful picker. one instance per game.

    state is the tilt accumulator and the loss history; both reset by
    constructing a new instance, which is what you want between games.
    """

    def __init__(self, rating: int = 1800, seed: int | None = None,
                 profile: Profile | None = None):
        self.profile = profile or profile_for(rating)
        self.rng = random.Random(seed)
        self.tilt = 0.0
        self.losses: list[int] = []
        self.rolls = 0

    # ---- pick

    def pick(self, candidates, ctx: dict | None = None):
        """choose a move. returns (uci, info).

        info carries rank (1-based), loss_cp, the top-1 roll, tilt and the
        branch that produced the move: best | softmax | blunder | mate |
        lost | forced. log it and you can measure the real acpl afterwards.
        """
        ctx = {**DEFAULT_CTX, **(ctx or {})}
        cands = [(str(u), int(c)) for u, c in candidates if u and len(str(u)) >= 4]
        if not cands:
            raise ValueError("humanize.pick: no usable candidates")
        cands.sort(key=lambda c: c[1], reverse=True)
        best_uci, best_cp = cands[0]
        self.rolls += 1

        info = {
            "rank": 1, "loss_cp": 0, "top1_roll": None,
            "tilt": round(self.tilt, 3), "branch": "forced",
        }

        if len(cands) == 1:
            self._after(0)
            return best_uci, info

        if abs(best_cp) >= MATE_LOCK:
            info["branch"] = "mate"
            self._after(0)
            return best_uci, info

        if best_cp < LOST_EVAL:
            info["branch"] = "lost"
            self._after(0)
            return best_uci, info

        # one categorical draw decides the class of move. keeping the three
        # branches exclusive is what makes `top1` and `blunder` independent
        # dials instead of one being a leftover of the other.
        p_best = self._top1_probability(ctx)
        p_blunder = max(0.0, self.profile.blunder)
        roll = self.rng.random()
        info["top1_roll"] = round(roll, 4)

        if roll < p_best:
            info["branch"] = "best"
            self._after(0)
            return best_uci, info

        if roll < p_best + p_blunder:
            pool = [(i, u, c) for i, (u, c) in enumerate(cands[1:], 2)
                    if BLUNDER_LO <= best_cp - c <= BLUNDER_HI]
            if not pool:
                # stockfish's own alternatives are all quiet here, which is the
                # common case. a real blunder is a move the engine dislikes, so
                # take the worst thing in the pool if it clears the bar.
                worst = min(cands[1:], key=lambda c: c[1])
                if best_cp - worst[1] >= BLUNDER_LO:
                    pool = [(len(cands), worst[0], worst[1])]
            if pool:
                idx, uci, cp = self.rng.choice(pool)
                loss = best_cp - cp
                info.update(rank=idx, loss_cp=loss, branch="blunder")
                self._after(loss)
                return uci, info
            # no howler available in this pool: fall through to imprecision.
            info["branch"] = "blunder_unavailable"

        # ordinary imprecision: softmax over the non-best candidates that are
        # still only imprecision. anything at or past the blunder line is
        # excluded here, so the howler rate stays exactly `Profile.blunder`
        # instead of leaking out of a hot softmax tail.
        rest = [c for c in cands[1:] if best_cp - c[1] < BLUNDER_LO]
        if not rest:
            info["branch"] = "best"
            self._after(0)
            return best_uci, info
        tau = self.profile.tau
        weights = [math.exp(-(best_cp - c) / tau) for _, c in rest]
        total = sum(weights)
        if total <= 0.0:
            info["branch"] = "best"
            self._after(0)
            return best_uci, info
        r = self.rng.random() * total
        acc = 0.0
        chosen_idx, chosen = 0, rest[0]
        for i, w in enumerate(weights):
            acc += w
            if r <= acc:
                chosen_idx, chosen = i, rest[i]
                break
        uci, cp = chosen
        loss = best_cp - cp
        info.update(rank=chosen_idx + 2, loss_cp=loss, branch="softmax")
        self._after(loss)
        return uci, info

    def _top1_probability(self, ctx: dict) -> float:
        p = self.profile.top1
        if ctx.get("ply", 0) < 12:
            # opening moves are the ones everybody knows; playing the second
            # choice at move 4 is more suspicious than at move 24
            p *= 0.70
        if ctx.get("phase") == "endgame":
            p *= 1.15
        p *= 1.0 - 0.30 * self.tilt
        return max(0.02, min(0.95, p))

    def _after(self, loss: int) -> None:
        self.losses.append(loss)
        self.tilt *= 0.85
        if loss > BLUNDER_LO:
            self.tilt = min(1.0, self.tilt + 0.6)

    # ---- timing

    def think_seconds(self, ctx: dict | None = None, spread_cp: int = 0,
                      forced: bool = False) -> float:
        """seconds to wait before playing. rounded to 10ms.

        forced/recapture moves are fast; a small fraction of moves are the
        long think that humans do on a decision they cannot make.
        """
        ctx = {**DEFAULT_CTX, **(ctx or {})}
        p = self.profile
        if forced:
            return round(self.rng.uniform(0.30, 0.90), 2)
        if self.rng.random() < 0.08:
            return round(self.rng.uniform(0.15, 0.40), 2)
        if self.rng.random() < 0.03:
            return round(min(30.0, p.think_s * 4.0 * self.rng.uniform(0.8, 1.3)), 2)
        t = p.think_s * math.exp(p.sigma * self.rng.gauss(0.0, 1.0))
        complexity = 1.0 + min(0.6, max(0, int(spread_cp)) / 400.0)
        if ctx.get("phase") == "endgame":
            complexity *= 0.80
        # a lognormal is right-skewed, so its median is not the median of the
        # sampled pool once the fast/slow overrides mix in. divide it back out.
        t *= complexity / THINK_BIAS
        return round(max(0.40, min(30.0, t)), 2)

    # ---- cursor

    def mouse_path(self, x0: int, y0: int, x1: int, y1: int,
                   steps: int | None = None) -> list[tuple[int, int]]:
        """points to walk the cursor through, instead of SetCursorPos teleport.

        cubic bezier with a perpendicular bow of 3-12% of the distance and an
        ease-out spacing: fast launch, slow settle. ends exactly on the target.
        """
        steps = steps or self.rng.randint(12, 40)
        dx, dy = x1 - x0, y1 - y0
        dist = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / dist, dx / dist
        bend = dist * self.rng.uniform(0.03, 0.12) * self.rng.choice((-1.0, 1.0))
        c1 = (x0 + dx / 3.0 + nx * bend, y0 + dy / 3.0 + ny * bend)
        c2 = (x0 + 2.0 * dx / 3.0 + nx * bend * 0.6,
              y0 + 2.0 * dy / 3.0 + ny * bend * 0.6)

        pts: list[tuple[int, int]] = []
        for i in range(steps + 1):
            t = i / steps
            u = 1.0 - (1.0 - t) ** 2.2
            v = 1.0 - u
            bx = (v ** 3) * x0 + 3 * (v ** 2) * u * c1[0] + 3 * v * (u ** 2) * c2[0] + (u ** 3) * x1
            by = (v ** 3) * y0 + 3 * (v ** 2) * u * c1[1] + 3 * v * (u ** 2) * c2[1] + (u ** 3) * y1
            if 0 < i < steps:
                bx += self.rng.uniform(-1.0, 1.0)
                by += self.rng.uniform(-1.0, 1.0)
            pts.append((int(round(bx)), int(round(by))))
        pts[0] = (int(x0), int(y0))
        pts[-1] = (int(x1), int(y1))
        return pts


# ---------------------------------------------------------------- helpers

def phase_from_material(piece_count: int) -> str:
    """cheap phase label from the number of pieces still on the board."""
    if piece_count >= 28:
        return "opening"
    if piece_count <= 12:
        return "endgame"
    return "middlegame"


def ctx_from_fen(fen: str, ply: int = 0) -> dict:
    """build a ctx dict from a FEN without importing the overlay."""
    parts = (fen or "").split()
    placement = parts[0] if parts else ""
    pieces = sum(1 for ch in placement if ch.isalpha())
    return {"ply": int(ply), "phase": phase_from_material(pieces), "eval": 0}


# ---------------------------------------------------------------- self check

def _simulate(rating: int, n: int, seed: int, pool_gap: float = 60.0) -> dict:
    """drive pick/think over a synthetic multipv-5 pool and measure.

    the pool is sorted exponential gaps, which is roughly how stockfish's
    multi-pv scores fan out in a middlegame. this measures the module, not
    the pool: top1 and blunder are the module's own dials.
    """
    h = Humanizer(rating, seed=seed)
    ranks: list[int] = []
    losses: list[int] = []
    thinks: list[float] = []
    for i in range(n):
        gaps = sorted(h.rng.expovariate(1.0 / pool_gap) for _ in range(4))
        cum, acc = [], 0.0
        for g in gaps:
            acc += g
            cum.append(min(600.0, acc))
        cands = [("a1a2", 0)]
        for j, l in enumerate(cum):
            cands.append((f"{chr(97 + j)}1{chr(97 + j)}2", -int(round(l))))
        _uci, info = h.pick(cands, {"ply": 20, "phase": "middlegame"})
        ranks.append(info["rank"])
        losses.append(info["loss_cp"])
        thinks.append(h.think_seconds(spread_cp=int(cum[-1])))

    top1 = sum(1 for r in ranks if r == 1) / n
    blunder = sum(1 for l in losses if l >= BLUNDER_LO) / n
    return {
        "top1": top1,
        "acpl": statistics.fmean(losses),
        "blunder": blunder,
        "think_med": statistics.median(thinks),
        "think_p90": sorted(thinks)[int(0.9 * (n - 1))],
        "ranks": {r: ranks.count(r) for r in sorted(set(ranks))},
    }


def _main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="humanize self check")
    ap.add_argument("--sim", type=int, default=400, help="moves to simulate")
    ap.add_argument("--rating", type=int, default=1800)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--gap", type=float, default=60.0,
                    help="mean cp gap between multipv candidates")
    args = ap.parse_args(argv)

    prof = profile_for(args.rating)
    m = _simulate(args.rating, args.sim, args.seed, args.gap)

    print(f"profile {prof.rating}  sim {args.sim} moves  pool gap {args.gap:.0f}cp")
    print(f"  top1     {m['top1']:.3f}   target {prof.top1:.3f}")
    print(f"  acpl     {m['acpl']:.1f}    target {prof.acpl:.1f} (pool-relative)")
    print(f"  blunder  {m['blunder']:.3f}   target {prof.blunder:.3f}")
    print(f"  think    med {m['think_med']:.2f}s  p90 {m['think_p90']:.2f}s"
          f"   target med {prof.think_s:.2f}s")
    print("  ranks    " + "  ".join(f"{k}:{v}" for k, v in m["ranks"].items()))

    # tolerances are sampling noise at default --sim, plus 20% on mode dials.
    # blunder also depends on the pool: a roll only becomes a howler if some
    # candidate is actually >=150cp away, so its measured rate sits a little
    # under the dial by construction and needs the absolute floor.
    checks = [
        ("top1", abs(m["top1"] - prof.top1) <= 0.07),
        ("blunder", abs(m["blunder"] - prof.blunder) <= 0.25 * prof.blunder + 0.009),
        ("think", abs(m["think_med"] - prof.think_s) <= 0.30 * prof.think_s),
        ("acpl", 0.55 * prof.acpl <= m["acpl"] <= prof.acpl * 1.75),
    ]
    bad = [name for name, ok in checks if not ok]
    print("  " + ("PASS" if not bad else "FAIL: " + ", ".join(bad)))
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(_main())

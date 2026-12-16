import math
import random
import time

MATE = 100000  # centipawns para un mate


def ctx_from_fen(fen: str) -> dict:
    """Construye contexto del humanizer desde un FEN: ply, nº de movimiento, turno."""
    ctx = {"ply": 0, "move_number": 1, "turn": "w"}
    try:
        parts = fen.split()
        if len(parts) >= 6:
            turn = parts[1]
            full = int(parts[5])
            half = int(parts[4])
            ctx["turn"] = turn
            ctx["move_number"] = full
            ctx["halfmove"] = half
            ctx["ply"] = (full - 1) * 2 + (0 if turn == "w" else 1)
    except Exception:
        pass
    return ctx


def _ease(t):
    """ease-in-out cubic: lento al inicio, rápido en medio, lento al final."""
    return t * t * (3.0 - 2.0 * t)


class Humanizer:
    def __init__(self, rating=1800):
        # se le pasa rating (int) desde overlay.py; soporta config dict por si acaso
        if isinstance(rating, dict):
            cfg = rating
            rating = cfg.get("rating", cfg.get("human_rating", 1800))
        self.rating = max(400, min(2800, int(rating)))
        self.rng = random.Random()
        self._reseed()
        self.last_move_time = None
        self.move_times = []
        self.error_budget = 1.0
        self.blunder_count = 0
        self._last_arrow_frame = 0
        self._last_error_time = 0.0
        self._consecutive_best = 0
        self._last_pick_info = {}

    def _reseed(self):
        self.rng.seed(int(time.time() * 1000000) ^ id(self))

    def _clamp(self, value, lo, hi):
        return max(lo, min(hi, value))

    def jitter(self, value, pct=0.10):
        return value * (1.0 + self.rng.uniform(-pct, pct))

    # ---------------- tiempo de pensar: distribución humana ----------------
    def think_seconds(self, ctx=None, spread_cp=0, forced=False):
        """Segundos que 'piensa' antes de jugar. Distribución amplia, sin patrones rígidos."""
        ctx = ctx or {}
        ply = int(ctx.get("ply", 0))
        base = self._base_think(ply)

        # pensamiento profundo ocasional (imita duda real / presión de tiempo)
        if self.rng.random() < 0.06:
            base *= self.rng.uniform(1.8, 3.2)

        # más spread entre candidatos = un poco más de tiempo
        if spread_cp and spread_cp > 50:
            base *= 1.0 + min(spread_cp, 500) / 2000.0

        # jugada forzada = más rápido
        if forced:
            base *= self.rng.uniform(0.25, 0.60)

        # fatiga en final: a veces se acelera (presión de tiempo)
        if ply > 60 and self.rng.random() < 0.15:
            base *= self.rng.uniform(0.40, 0.90)

        t = self.jitter(base, 0.30)
        return self._clamp(t, 0.35, 45.0)

    def _base_think(self, ply):
        # centro ~1.2s, varía por fase pero sin reglas rígidas (abertura no siempre rápida)
        if ply < 12:
            phase = self.rng.uniform(0.5, 1.1)
        elif ply < 30:
            phase = self.rng.uniform(0.8, 1.6)
        elif ply < 60:
            phase = self.rng.uniform(1.0, 2.2)
        else:
            phase = self.rng.uniform(0.9, 2.6)
        return 1.2 * phase

    # ---------------- errores humanos: ocurren incluso ganando ----------------
    def should_make_error(self, ply, engine_cp, my_cp):
        """Decide si inyectar un error humano. Devuelve tipo de error o None."""
        now = time.monotonic()
        # nunca dos errores muy juntos
        if now - self._last_error_time < 8.0:
            return None
        # presupuesto se regenera lento
        self.error_budget = min(1.0, self.error_budget + 0.05)
        if self.error_budget < 0.25:
            return None

        # base por rating (menor rating = más errores)
        table = {1200: 0.18, 1500: 0.12, 1800: 0.08, 2000: 0.05, 2200: 0.03, 2400: 0.015, 2600: 0.008, 2800: 0.004, 3000: 0.002, 3200: 0.001, 3500: 0.0005}
        p = self._rating_prob(table)

        # posiciones tácticas = más fallos humanos
        if abs(engine_cp) > 300:
            p *= 1.4
        # final/presión de tiempo
        if ply > 50:
            p *= 1.3

        p = self._clamp(p, 0.005, 0.45)
        if self.rng.random() >= p:
            return None

        self.error_budget -= 0.35
        self._last_error_time = now
        self.blunder_count += 1
        return self._pick_error_type()

    def _rating_prob(self, table):
        keys = sorted(table)
        if self.rating <= keys[0]:
            return table[keys[0]]
        if self.rating >= keys[-1]:
            return table[keys[-1]]
        for i in range(len(keys) - 1):
            if keys[i] <= self.rating <= keys[i + 1]:
                k0, k1 = keys[i], keys[i + 1]
                t = (self.rating - k0) / (k1 - k0)
                return table[k0] + (table[k1] - table[k0]) * t
        return table[keys[-1]]

    def _pick_error_type(self):
        r = self.rng.random()
        if self.rating <= 1400:
            weights = [0.45, 0.35, 0.20]
        elif self.rating <= 1800:
            weights = [0.55, 0.33, 0.12]
        elif self.rating <= 2100:
            weights = [0.65, 0.28, 0.07]
        else:
            weights = [0.78, 0.20, 0.02]
        types = ["inaccuracy", "mistake", "blunder"]
        return self.rng.choices(types, weights=weights)[0]

    # ---------------- elección de jugada ----------------
    def pick(self, cands, ctx):
        """Elige una jugada entre candidatos del motor. Devuelve (uci, info)."""
        if not cands:
            return None, {"branch": "none", "loss_cp": 0}
        ctx = ctx or {}
        cands = sorted(cands, key=lambda t: -t[1])
        best = cands[0]
        best_cp = self._cp(best[1])
        best_v = best_cp

        roll = self.rng.random()
        p_error = self._error_chance(ctx)
        branch = "best"
        chosen = best
        loss = 0

        if roll < p_error:
            worse = [c for c in cands[1:] if self._cp(c[1]) < best_v - 15]
            if worse:
                worse.sort(key=lambda t: -self._cp(t[1]))
                pool = worse[: max(2, len(worse) // 2)]
                chosen = self.rng.choice(pool)
                loss = best_v - self._cp(chosen[1])
                if loss >= 200:
                    branch = "blunder"
                elif loss >= 80:
                    branch = "mistake"
                else:
                    branch = "inaccuracy"
                self._consecutive_best = 0
        else:
            self._consecutive_best += 1

        # desliz ocasional: jugada fuera de los candidatos principales
        if self.rng.random() < 0.015 and len(cands) > 1:
            chosen = self.rng.choice(cands[1:])
            branch = "slip"
            loss = best_v - self._cp(chosen[1])

        info = {
            "branch": branch,
            "loss_cp": loss,
            "best_cp": best_v,
            "chosen_cp": self._cp(chosen[1]),
        }
        self._last_pick_info = info
        return chosen[0], info

    def _cp(self, val):
        if val is None:
            return -MATE
        try:
            return int(val)
        except (TypeError, ValueError):
            return -MATE

    def _error_chance(self, ctx):
        table = {1200: 0.22, 1500: 0.14, 1800: 0.09, 2000: 0.055, 2200: 0.03, 2400: 0.01, 2600: 0.005, 2800: 0.002, 3000: 0.001, 3200: 0.0005, 3500: 0.0002}
        p = self._rating_prob(table)
        p = min(0.5, p + self._consecutive_best * 0.015)
        ply = int(ctx.get("ply", 0))
        if ply > 55:
            p *= 1.3
        return self._clamp(p, 0.0, 0.5)

    # ---------------- trazado del ratón: curva + tiempo variable ----------------
    def mouse_path_with_timing(self, x0, y0, x1, y1, duration=None):
        """Trayectoria curva (bézier) con tiempo variable por punto.

        Devuelve lista de (x, y, delay_ms). Los humanos no se mueven a 60fps
        constante: aceleran, frenan, hacen micro-pausas y el tiempo entre
        puntos varía. Esto rompe el patrón de "movimiento lineal a velocidad
        fija" que los anti-cheat detectan fácilmente.
        """
        if duration is None:
            duration = self.rng.uniform(0.25, 0.75)

        dx = x1 - x0
        dy = y1 - y0
        length = math.hypot(dx, dy) or 1.0
        ux, uy = -dy / length, dx / length  # perpendicular
        curvature = self.rng.uniform(0.05, 0.25)
        side = 1 if self.rng.random() < 0.5 else -1
        cx = (x0 + x1) / 2 + ux * length * curvature * side
        cy = (y0 + y1) / 2 + uy * length * curvature * side

        # número de puntos variable (no fijo a 60fps)
        n_points = self.rng.randint(12, 30)
        points = []

        for i in range(n_points + 1):
            t = i / n_points
            et = _ease(t)

            bx = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t * t * x1
            by = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t * t * y1

            # jitter espacial por punto
            jx = self.rng.uniform(-3.0, 3.0)
            jy = self.rng.uniform(-3.0, 3.0)

            x = int(bx + jx)
            y = int(by + jy)

            # tiempo entre puntos: variable, con pausas ocasionales
            if i == 0:
                delay = 0
            else:
                base_delay = self.rng.uniform(8, 20)
                # micro-pausa ocasional (duda humana durante el movimiento)
                if self.rng.random() < 0.08:
                    base_delay *= self.rng.uniform(2.5, 5.0)
                # easing en el tiempo: más lento al principio y al final
                speed_factor = 1.0 + abs(et - t) * 2.0
                delay = base_delay * speed_factor

            points.append((x, y, int(delay)))

        return points

    def mouse_path(self, x0, y0, x1, y1, duration=None):
        """API retrocompatible: devuelve solo (x, y) sin tiempos."""
        pts = self.mouse_path_with_timing(x0, y0, x1, y1, duration)
        return [(x, y) for x, y, _ in pts]

    def hesitation_path(self, center, origin, dest, sq):
        """Paso que se detiene brevemente cerca del centro del tablero (duda).

        Devuelve puntos con tiempo incluido: pausa en el centro.
        """
        c0 = self.mouse_path_with_timing(origin[0], origin[1], int(center[0]), int(center[1]),
                                         self.rng.uniform(0.20, 0.40))
        c1 = self.mouse_path_with_timing(int(center[0]), int(center[1]), dest[0], dest[1],
                                         self.rng.uniform(0.25, 0.55))
        if c0 and c1:
            last = c0[-1]
            # pausa en el centro: dos puntos estáticos con delay
            c0.append((last[0], last[1], int(self.rng.uniform(150, 400))))
            c0.append((last[0], last[1], int(self.rng.uniform(150, 400))))
        return c0 + c1[1:]

    # ---------------- flecha: tiempo variable, no rígido ----------------
    def arrow_timing(self, now_ms=None):
        if now_ms is None:
            now_ms = int(time.monotonic() * 1000)
        gap = self.rng.uniform(2200, 4200)
        if now_ms - self._last_arrow_frame < gap:
            return False
        self._last_arrow_frame = now_ms
        return True

    def record_move(self, move_time_sec):
        self.move_times.append(float(move_time_sec))
        if len(self.move_times) > 50:
            self.move_times.pop(0)
        self.last_move_time = time.monotonic()
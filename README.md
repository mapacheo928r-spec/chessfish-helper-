# ♟️ Chess Fish Helper

**Asistente de ajedrez local que lee el tablero de tu pantalla y te muestra la mejor jugada.** Funciona sobre cualquier tablero visible en pantalla — chess.com, Roblox, lichess, etc. — sin extensiones de navegador, sin inyección de código, sin tocar la página.

Corre un motor **Stockfish** local en tu PC y dibuja una flecha con la mejor jugada encima del tablero, en una ventana transparente que puedes dejar abierta mientras juegas.

---

## ✨ ¿Qué hace?

| Función | Descripción |
|---|---|
| 🔍 **Lee el tablero de la pantalla** | Captura la pantalla con GDI (Windows), detecta el tablero automáticamente y reconoce cada pieza |
| 🧠 **Motor Stockfish local** | Analiza la posición en tiempo real y calcula la mejor jugada — nada se sube a internet |
| 🎯 **Flecha de la mejor jugada** | Dibuja una flecha verde sobre el tablero indicando el mejor movimiento |
| 🤖 **Auto-jugada humanizada** | Opcional: mueve el ratón con curva Bézier, piensa como un humano y puede cometer errores según el nivel que elijas (1200 → 3500) |
| ♟️ **Cualquier plataforma** | Funciona en cualquier tablero que se vea en pantalla — no depende del sitio web |

---

## 🖥️ Modo principal: Overlay de pantalla (recomendado)

Es el modo sin extensiones. Lee los píxeles del tablero, corre Stockfish local y dibuja flechas encima.

### Requisitos

- **Windows** 10/11
- **Python 3.10 o superior** (recomendado 3.11/3.12 — 3.14 tenía problemas con tkinter)
- **Binario de Stockfish** descargado de https://stockfishchess.org/download/
  - Elige la build para tu CPU, por ejemplo `stockfish-windows-x86-64-avx2.exe`
  - Guarda la ruta del `.exe`, la necesitarás después

### Cómo ejecutarlo

Opción A — con el lanzador incluido:

```powershell
git clone https://github.com/mapacheo928r-spec/chessfish-helper-.git
cd chessfish-helper-
.\run-screen-overlay.bat
```

Opción B — directo con Python:

```powershell
cd screen
python overlay.py
```

---

## 🚀 Configuración paso a paso (primera vez)

Sigue estos pasos **en orden** la primera vez. Luego la app recuerda todo.

1. **Abrir el tablero en pantalla** — un partida en chess.com, Roblox, lichess, lo que sea. Cuanto más grande el tablero en pantalla, mejor lee.
2. **Seleccionar el motor** — en la app, en el campo de arriba pon la ruta a tu `stockfish.exe` (o usa el botón `...`). Pulsa **start**. Debe decir `engine ready`.
3. **Detectar el tablero**
   - Pulsa **auto**: busca el tablero solo. Es la vía recomendada, pruébala primero.
   - Si no lo encuentra, pulsa **calibrate** y arrastra un recuadro alrededor del tablero.
4. **Aprender las piezas** — pulsa **learn pieces**.
   - Lo ideal es tener el tablero en la **posición inicial** (move 0), así aprende las 12 piezas de una.
   - Si ya hay piezas movidas, entra en **modo libre**: te pregunta una por una qué pieza hay en cada casilla (por ejemplo `wP`, `bN`, `wQ`). Puedes dejar alguna vacía y aprenderla después.
5. **Elegir tu color** — el selector `w`/`b`. Si juegas con negras, el tablero se voltea solo.
6. **Ajustar opciones**:
   - `my turn`: solo muestra flecha cuando es tu turno (recomendado)
   - `arrows`: mostrar/ocultar flechas
   - `auto`: **juega por ti** haciendo clic en pantalla (úsalo bajo tu responsabilidad)
   - `human`: activa el modo humanizado (errores y tiempo de pensamiento realistas)
   - `rating`: nivel simulado de 1200 a 3500 — a partir de 2800 el comportamiento es prácticamente motor puro
7. **Pulsa start live** — ya está corriendo. La flecha aparece sobre el tablero en tu turno.

---

## 🎮 Controles de la interfaz

| Botón / opción | Para qué sirve |
|---|---|
| `calibrate` | Arrastra un recuadro alrededor del tablero manualmente |
| `auto` | Detecta el tablero automáticamente (recomendado, va primero) |
| `learn pieces` | Aprende las piezas del tablero actual. Ideal en move 0; acepta modo libre si no |
| `scan once` | Lee y analiza el tablero una sola vez (para probar) |
| `start live` | Arranca el modo en vivo: lee, analiza y dibuja flechas |
| `reset position` | Limpia el estado si la visión se desincroniza |
| `log` | Abre la carpeta de logs (útil para reportar errores) |
| `flipped` | Tablero visto desde el lado negro. Sigue al selector `w`/`b`, no lo toques a mano |
| `arrows` | Activa/desactiva las flechas |
| `my turn` | Solo muestra/juega cuando es el turno de tu color |
| `auto` | Hace clic con la mejor jugada (mueve el ratón solo) |
| `w / b` | Tu color. `b` también voltea el tablero |
| `depth 10–20` | Profundidad de cálculo de Stockfish. Más alto = más fuerte y más lento |
| `human / rating` | Modo humanizado y nivel simulado (1200 → 3500) |

---

## ⚙️ Cómo funciona por dentro

### 1. Captura de pantalla (sin hooks, sin inyección)
Usa llamadas GDI de Windows (`BitBlt`, `GetDIBits`) para capturar la región del tablero. **No injecta código en el navegador ni en el juego** — solo lee píxeles de la pantalla, igual que una captura.

### 2. Detección del tablero
Busca la **firma de rejilla de nueve líneas**: un tablero de ajedrez es lo único en una página con nueve líneas espaciadas uniformemente cruzando el tablero de lado a lado (ocho bordes de casilla + el marco exterior). Eso hace que `auto` sea fiable y que un rectángulo desalineado se rechace en vez de aceptarse en silencio.

### 3. Reconocimiento de piezas
- Cada casilla se samplea en una rejilla de 16×16 píxeles.
- El color de la pieza se decide por **croma** (saturación), no por brillo: las casillas de chess.com son verdes (saturación 28–67) y las piezas son gris neutro (0–4). Así un peón blanco sobre casilla clara no se confunde.
- La forma se identifica por **solapamiento de silueta** (IoU) contra plantillas aprendidas — el mismo peñón en casilla clara u oscura tiene una silueta casi idéntica, mientras que su vector de luminancia se invierte.

### 4. Aprendizaje de plantillas
`learn pieces` captura las piezas visibles y guarda sus siluetas en `screen/templates.json`. Así el reconocimiento se adapta al tema de tu tablero (incluidos temas 3D de Roblox).

### 5. Seguimiento de jugadas
Compara el tablero actual con el anterior para detectar qué pieza se movió, actualiza el turno, enroque, peón al paso y medio-movimiento. Construye el FEN válido antes de enviarlo al motor.

### 6. Motor Stockfish
Se lanza como proceso UCI local (`subprocess`) y se le envía el FEN con `go depth N`. Devuelve `bestmove` y líneas MultiPV. **El motor se reinicia solo si se cae.**

### 7. Overlay
Ventana de Tkinter `overrideredirect`, `topmost`, `transparentcolor`, click-through (`WS_EX_TRANSPARENT`) y excluida de la captura (`WDA_EXCLUDEFROMCAPTURE`) para que no se capture a sí misma.

---

## 🤖 Auto-jugada humanizada

Con `auto` activado la app mueve el ratón y hace clic por ti. El módulo `screen/humanize.py` hace que no parezca un robot:

- **Tiempo de pensamiento** variable por fase de la partida (apertura, medio juego, final), con pausas ocasionales.
- **Curva Bézier** en el movimiento del ratón con jitter espacial y temblor, no línea recta a velocidad fija.
- **Dudas**: a veces el ratón pasa por el centro del tablero antes de ir al destino.
- **Inyección de errores**: según el `rating` elegido, a veces elige la 2ª o 3ª mejor jugada en vez de la mejor. A 2400 casi nunca falla; a 1200 fallaoften.
- **Niveles disponibles**: 1200, 1500, 1800, 2000, 2200, 2400, 2600, 2800, 3000, 3200, **3500**. Por encima de 2800 la tasa de error es básicamente cero: es el motor puro.

**Para fuerza bruta total** (motor puro, sin errores simulados): **desactiva `human`**. La flecha mostrará siempre la mejor jugada de Stockfish.

---

## ⚠️ Límites y notas

- Funciona mejor con **temas de piezas 2D** de buen contraste. Los temas 3D exóticos pueden necesitar re-aprender las piezas (`learn pieces` de nuevo).
- Si el tablero se mueve o redimensiona, pulsa `auto` otra vez.
- El reconocimiento de jugada es por visión; en casos raros de promoción o enroque, pulsa `reset position` o `learn pieces` desde una posición conocida.
- Si un cuadrado no se puede leer, se marca como **ocupado** (no vacío), y las flechas cuya ruta lo cruce se bloquean — así una flecha nunca atraviesa una pieza que falló al leer.
- Los logs quedan en `screen/debug-log-YYYYMMDD.jsonl`. Si algo va mal, envía ese archivo con una descripción del problema.
- **Importante**: chess.com detecta asistencia externa. El uso de la auto-jugada es bajo tu propia responsabilidad.

---

## 🧩 Otros modos incluidos

Paquete completo con varias formas de usar el motor:

| Carpeta | Qué es | ¿Extensión? |
|---|---|---|
| `screen/` | **Overlay de pantalla** (el principal, sin extensión) | No |
| `web-panel/` | Panel web local + bookmarklet para sacar el FEN | No |
| `desktop/` | Ventana flotante siempre visible para analizar FEN | No |
| `userscript/` | Overlay dentro de la página con Tampermonkey/Violentmonkey | Sí |
| `extension/` | Extensión desempaquetada MV3 para Chrome | Sí (unpacked) |

### Panel web local
```powershell
cd web-panel
python server.py
```
Abre `http://127.0.0.1:8765` y usa el bookmarklet de `web-panel/bookmarklet.txt` para copiar el FEN.

### Ventana de escritorio
```powershell
cd desktop
python mango_chess_window.py
```
Pega un FEN o activa el portapapeles automático.

### Userscript / extensión
Instala Tampermonkey/Violentmonkey y pega `userscript/mango-chess.user.js`, o carga `extension/` desempaquetada desde `chrome://extensions`.

---

## ⭐ Apoya el proyecto

Si te sirvió esta herramienta, **dale una estrella al repositorio**:

👉 https://github.com/mapacheo928r-spec/chessfish-helper-.git

**Haremos actualizaciones constantes** — mejoras en el reconocimiento de piezas 3D, más temas soportados, nuevos modos y optimizaciones del motor. La estrella ayuda a que el proyecto crezca y siga recibiendo updates.

---

## 📄 Notas técnicas

- El FEN por DOM puede perder enroque/peón al paso/relojes; se prefiere el FEN de la API del juego.
- Los modos de navegador usan stockfish.js 10.0.2; los modos de pantalla/escritorio usan tu binario local de Stockfish.
- Las políticas CSP de algunas páginas pueden bloquear workers/fetches; el panel local y el modo de escritorio lo evitan.

---

## 🗺️ Roadmap

- [ ] Mejor reconocimiento de piezas 3D (Roblox, lichess themes)
- [ ] Modo análisis multi-tablero (varias partidas a la vez)
- [ ] Perfiles de "humano" por apertura concreta
- [ ] Detección automática de fin de partida y resumen de errores
- [ ] Empaquetado como ejecutable auto-contenido

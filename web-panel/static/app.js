(() => {
  'use strict';

  const ENGINE_URLS = [
    'https://cdn.jsdelivr.net/npm/stockfish.js@10.0.2/stockfish.js',
    'https://unpkg.com/stockfish.js@10.0.2/stockfish.js',
    'https://cdnjs.cloudflare.com/ajax/libs/stockfish.js/10.0.2/stockfish.js',
  ];

  const START_FEN = 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1';
  const PIECE_GLYPH = {
    K: '♔', Q: '♕', R: '♖', B: '♗', N: '♘', P: '♙',
    k: '♚', q: '♛', r: '♜', b: '♝', n: '♞', p: '♟',
  };
  const ARROW_COLORS = ['#00c853', '#ffaa00', '#508cff', '#c878ff', '#ff5a5a'];

  const el = (id) => document.getElementById(id);
  const state = {
    engine: null,
    ready: false,
    searching: false,
    discard: false,
    pendingFen: null,
    lastFen: '',
    lastBest: null,
    lines: new Map(),
    stopTimer: null,
  };

  function clamp(n, min, max) { return Math.max(min, Math.min(max, n)); }

  function setStatus(text) { el('engine-status').textContent = text; }

  function normalizeFen(raw) {
    const fen = String(raw || '').trim().replace(/^"|"$/g, '');
    if (!fen) return null;
    const parts = fen.split(/\s+/);
    if (parts.length < 2) return null;
    const placement = parts[0];
    if (!/^([rnbqkpRNBQKP1-8]+\/){7}[rnbqkpRNBQKP1-8]+$/.test(placement)) return null;
    const turn = parts[1] === 'b' ? 'b' : 'w';
    const castling = parts[2] && /^(-|K?Q?k?q?)$/.test(parts[2]) ? parts[2] : '-';
    const ep = parts[3] && /^(-|[a-h][36])$/.test(parts[3]) ? parts[3] : '-';
    const half = parts[4] && /^\d+$/.test(parts[4]) ? parts[4] : '0';
    const full = parts[5] && /^\d+$/.test(parts[5]) ? parts[5] : '1';
    return `${placement} ${turn} ${castling} ${ep} ${half} ${full}`;
  }

  function boardFromFen(fen) {
    const placement = fen.split(/\s+/)[0];
    return placement.split('/').map((rank) => {
      const row = [];
      for (const ch of rank) {
        if (/\d/.test(ch)) {
          for (let i = 0; i < parseInt(ch, 10); i++) row.push(null);
        } else {
          row.push(ch);
        }
      }
      return row;
    });
  }

  function parseInfo(line) {
    const out = { depth: 0, multipv: 1, score: null, pv: [] };
    const t = line.split(/\s+/);
    for (let i = 1; i < t.length; i++) {
      const tok = t[i];
      if (tok === 'depth') out.depth = parseInt(t[++i], 10) || 0;
      else if (tok === 'multipv') out.multipv = parseInt(t[++i], 10) || 1;
      else if (tok === 'score') {
        const kind = t[++i];
        const val = parseInt(t[++i], 10) || 0;
        out.score = { kind, val };
      } else if (tok === 'pv') {
        out.pv = t.slice(i + 1).filter(Boolean);
        break;
      }
    }
    return out;
  }

  function scoreWhite(score, turn) {
    if (!score) return null;
    const sign = turn === 'b' ? -1 : 1;
    return { kind: score.kind, val: score.val * sign };
  }

  function formatScore(score) {
    if (!score) return '--';
    if (score.kind === 'cp') {
      const v = score.val / 100;
      return v >= 0 ? `+${v.toFixed(2)}` : v.toFixed(2);
    }
    if (score.kind === 'mate') return score.val > 0 ? `M${score.val}` : `-M${Math.abs(score.val)}`;
    return '--';
  }

  function evalPercent(whiteScore) {
    if (!whiteScore) return 50;
    if (whiteScore.kind === 'mate') return whiteScore.val > 0 ? 100 : 0;
    const cp = clamp(whiteScore.val, -1000, 1000);
    return 50 + 50 * (2 / (1 + Math.exp(-0.004 * cp)) - 1);
  }

  function formatMove(uci) {
    if (!uci || uci.length < 4) return uci || '--';
    const promo = uci.length > 4 ? `=${uci[4].toUpperCase()}` : '';
    return `${uci.slice(0, 2)}-${uci.slice(2, 4)}${promo}`;
  }

  function squareCenter(square) {
    const file = square.charCodeAt(0) - 97;
    const rank = parseInt(square[1], 10) - 1;
    return { x: file * 12.5 + 6.25, y: (7 - rank) * 12.5 + 6.25 };
  }

  function drawBoard(fen, moves) {
    const board = boardFromFen(fen);
    const turn = fen.split(/\s+/)[1] || 'w';
    const svg = el('board');
    const parts = [];

    for (let r = 0; r < 8; r++) {
      for (let f = 0; f < 8; f++) {
        const light = (r + f) % 2 === 0;
        const x = f * 12.5;
        const y = r * 12.5;
        parts.push(`<rect x="${x}" y="${y}" width="12.5" height="12.5" fill="${light ? '#d8c7a1' : '#7a5c3a'}"></rect>`);
        if (f === 0) parts.push(`<text x="${x + 0.7}" y="${y + 2.2}" font-size="2.2" fill="${light ? '#7a5c3a' : '#eadcc3'}" font-family="Consolas, monospace">${8 - r}</text>`);
        if (r === 7) parts.push(`<text x="${x + 10.4}" y="${y + 11.8}" font-size="2.2" fill="${light ? '#7a5c3a' : '#eadcc3'}" font-family="Consolas, monospace">${String.fromCharCode(97 + f)}</text>`);
        const piece = board[r][f];
        if (piece) {
          const glyph = PIECE_GLYPH[piece] || piece;
          const isWhite = piece === piece.toUpperCase();
          parts.push(`<text x="${x + 6.25}" y="${y + 8.7}" text-anchor="middle" font-size="8.4" font-family="Segoe UI Symbol, Arial Unicode MS, serif" fill="${isWhite ? '#f6f6f0' : '#151515'}" stroke="${isWhite ? '#222' : '#ddd'}" stroke-width="0.18">${glyph}</text>`);
        }
      }
    }

    if (el('arrows').checked) {
      moves.slice(0, parseInt(el('multipv').value, 10) || 3).forEach((uci, idx) => {
        if (!uci || uci.length < 4) return;
        const from = uci.slice(0, 2);
        const to = uci.slice(2, 4);
        if (!/^[a-h][1-8]$/.test(from) || !/^[a-h][1-8]$/.test(to)) return;
        const a = squareCenter(from);
        const b = squareCenter(to);
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        const len = Math.hypot(dx, dy) || 1;
        const x1 = a.x + (dx / len) * 1.8;
        const y1 = a.y + (dy / len) * 1.8;
        const x2 = b.x - (dx / len) * 2.6;
        const y2 = b.y - (dy / len) * 2.6;
        const color = ARROW_COLORS[idx] || ARROW_COLORS[ARROW_COLORS.length - 1];
        parts.push(`<defs><marker id="ah-${idx}" markerWidth="4" markerHeight="4" refX="2.6" refY="2" orient="auto"><polygon points="0 0,4 2,0 4" fill="${color}"></polygon></marker></defs>`);
        parts.push(`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${color}" stroke-width="${idx === 0 ? 2.2 : 1.7}" stroke-linecap="round" marker-end="url(#ah-${idx})" opacity="${idx === 0 ? 1 : 0.88}"></line>`);
      });
    }

    svg.innerHTML = parts.join('');
    el('turn-meta').textContent = turn === 'w' ? 'white to move' : 'black to move';
    el('fen-short').textContent = `fen: ${fen.slice(0, 52)}${fen.length > 52 ? '…' : ''}`;
  }

  function renderEmpty(msg) {
    el('eval-text').textContent = '--';
    el('eval-fill').style.width = '50%';
    el('best-move').textContent = '--';
    el('best-meta').textContent = msg || 'no analysis';
    el('lines').innerHTML = '';
  }

  function renderLines() {
    const fen = normalizeFen(el('fen-input').value) || state.lastFen || START_FEN;
    const turn = fen.split(/\s+/)[1] || 'w';
    const entries = [...state.lines.entries()].sort((a, b) => a[0] - b[0]).map(([, v]) => v).filter((v) => v.pv && v.pv.length);
    if (!entries.length) {
      drawBoard(fen, []);
      return;
    }
    const best = entries[0];
    const white = scoreWhite(best.score, turn);
    el('eval-text').textContent = formatScore(white);
    el('eval-fill').style.width = `${evalPercent(white)}%`;
    const bestUci = best.pv[0] || state.lastBest;
    el('best-move').textContent = formatMove(bestUci);
    el('best-meta').textContent = `depth ${best.depth} | turn ${turn} | ${entries.length} line${entries.length > 1 ? 's' : ''}`;
    el('side-meta').textContent = `side: ${turn === 'w' ? 'white' : 'black'}`;

    el('lines').innerHTML = entries.map((entry, idx) => {
      const sw = scoreWhite(entry.score, turn);
      const pv = entry.pv.slice(0, 6).map(formatMove).join(' ');
      return `<div class="line"><div class="idx">${idx + 1}</div><div class="score">${formatScore(sw)}</div><div class="pv">${pv || '--'}</div></div>`;
    }).join('');

    drawBoard(fen, entries.map((e) => e.pv[0]).filter(Boolean));
  }

  async function fetchEngineScript() {
    let lastErr = null;
    for (const url of ENGINE_URLS) {
      try {
        const r = await fetch(url, { cache: 'force-cache' });
        if (!r.ok) throw new Error(`http ${r.status}`);
        const text = await r.text();
        if (text && text.length > 10000) return text;
      } catch (err) {
        lastErr = err;
      }
    }
    throw lastErr || new Error('engine fetch failed');
  }

  function createWorker(scriptText) {
    const blob = new Blob([scriptText], { type: 'application/javascript' });
    return new Worker(URL.createObjectURL(blob));
  }

  class UciEngine {
    constructor() {
      this.worker = null;
      this.listeners = new Set();
    }
    async init() {
      const script = await fetchEngineScript();
      this.worker = createWorker(script);
      this.worker.onmessage = (e) => this.onMessage(e.data);
      this.worker.onerror = (e) => this.emit({ type: 'error', error: String(e.message || e) });
      this.send('uci');
    }
    send(cmd) { if (this.worker) this.worker.postMessage(cmd); }
    onMessage(line) {
      if (typeof line !== 'string') line = String(line?.data ?? line ?? '');
      if (!line) return;
      if (line === 'uciok') { this.send('setoption name Threads value 1'); this.send('setoption name Hash value 64'); this.send('isready'); return; }
      if (line === 'readyok') { this.send('ucinewgame'); this.emit({ type: 'ready' }); return; }
      if (line.startsWith('info ')) { this.emit({ type: 'info', ...parseInfo(line) }); return; }
      if (line.startsWith('bestmove ')) {
        const parts = line.split(/\s+/);
        this.emit({ type: 'bestmove', best: parts[1] && parts[1] !== '(none)' ? parts[1] : null });
      }
    }
    on(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); }
    emit(msg) { for (const fn of this.listeners) fn(msg); }
    analyze(fen, depth, multipv) {
      this.send('stop');
      this.send(`setoption name MultiPV value ${multipv}`);
      this.send(`position fen ${fen}`);
      this.send(`go depth ${depth}`);
    }
    stop() { this.send('stop'); }
  }

  function startSearch(fen) {
    state.searching = true;
    state.discard = false;
    state.pendingFen = null;
    state.lastBest = null;
    state.lines.clear();
    setStatus('analyzing');
    state.engine.analyze(fen, parseInt(el('depth').value, 10) || 18, parseInt(el('multipv').value, 10) || 3);
  }

  function analyzeNow(force = false) {
    if (!state.ready || !state.engine) { setStatus('engine not ready'); return; }
    const fen = normalizeFen(el('fen-input').value);
    if (!fen) { setStatus('invalid fen'); return; }
    el('fen-input').value = fen;
    if (!force && fen === state.lastFen) return;
    state.lastFen = fen;

    if (state.searching) {
      state.pendingFen = fen;
      state.discard = true;
      clearTimeout(state.stopTimer);
      state.stopTimer = setTimeout(() => {
        if (!state.discard) return;
        state.discard = false;
        state.searching = false;
        const pending = state.pendingFen;
        state.pendingFen = null;
        if (pending) startSearch(pending);
      }, 1500);
      state.engine.stop();
      return;
    }
    startSearch(fen);
  }

  function wireEngine(engine) {
    engine.on((msg) => {
      if (msg.type === 'ready') {
        state.ready = true;
        setStatus('ready');
        drawBoard(normalizeFen(el('fen-input').value) || START_FEN, []);
        return;
      }
      if (msg.type === 'info' && msg.pv && msg.pv.length) {
        if (state.discard || !state.searching) return;
        const maxPv = parseInt(el('multipv').value, 10) || 3;
        if ((msg.multipv || 1) > maxPv) return;
        state.lines.set(msg.multipv || 1, msg);
        renderLines();
        return;
      }
      if (msg.type === 'bestmove') {
        clearTimeout(state.stopTimer);
        if (state.discard) {
          state.discard = false;
          state.searching = false;
          const pending = state.pendingFen;
          state.pendingFen = null;
          if (pending) startSearch(pending);
          return;
        }
        state.searching = false;
        state.lastBest = msg.best;
        setStatus('ready');
        if (!msg.best) renderEmpty('no legal move');
        else renderLines();
        return;
      }
      if (msg.type === 'error') {
        clearTimeout(state.stopTimer);
        state.searching = false;
        state.discard = false;
        setStatus('engine error');
        renderEmpty(String(msg.error || 'engine error'));
        console.error('[mango]', msg.error);
      }
    });
  }

  async function initEngine() {
    setStatus('loading engine');
    try {
      state.engine = new UciEngine();
      wireEngine(state.engine);
      await state.engine.init();
    } catch (err) {
      setStatus('engine failed');
      renderEmpty(String(err?.message || err));
      console.error('[mango]', err);
    }
  }

  async function pasteFromClipboard() {
    try {
      const text = await navigator.clipboard.readText();
      const fen = normalizeFen(text);
      if (!fen) { setStatus('clipboard not fen'); return; }
      el('fen-input').value = fen;
      el('fen-status').textContent = 'clipboard';
      analyzeNow(true);
    } catch (_) {
      setStatus('clipboard blocked');
    }
  }

  function wireUi() {
    el('depth').addEventListener('input', (e) => { el('depth-val').textContent = e.target.value; });
    el('depth').addEventListener('change', () => analyzeNow(true));
    el('multipv').addEventListener('input', (e) => { el('multipv-val').textContent = e.target.value; renderLines(); });
    el('multipv').addEventListener('change', () => analyzeNow(true));
    el('arrows').addEventListener('change', () => renderLines());
    el('analyze-btn').addEventListener('click', () => analyzeNow(true));
    el('stop-btn').addEventListener('click', () => { state.engine?.stop(); setStatus('stopped'); });
    el('copy-best-btn').addEventListener('click', async () => {
      const entries = [...state.lines.entries()].sort((a, b) => a[0] - b[0]).map(([, v]) => v);
      const best = entries[0]?.pv?.[0] || state.lastBest;
      if (!best) { setStatus('no best move'); return; }
      try { await navigator.clipboard.writeText(best); setStatus('best copied'); }
      catch (_) { setStatus('copy failed'); }
    });
    el('paste-fen-btn').addEventListener('click', pasteFromClipboard);
    el('load-start-btn').addEventListener('click', () => { el('fen-input').value = START_FEN; analyzeNow(true); });
    el('copy-fen-btn').addEventListener('click', async () => {
      const fen = normalizeFen(el('fen-input').value);
      if (!fen) return;
      try { await navigator.clipboard.writeText(fen); setStatus('fen copied'); }
      catch (_) { setStatus('copy failed'); }
    });

    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); analyzeNow(true); }
    });
  }

  function clipboardPoll() {
    setInterval(async () => {
      if (!el('auto-clipboard').checked) return;
      if (!document.hasFocus()) return;
      try {
        const text = await navigator.clipboard.readText();
        const fen = normalizeFen(text);
        if (!fen || fen === normalizeFen(el('fen-input').value)) return;
        el('fen-input').value = fen;
        el('fen-status').textContent = 'clipboard auto';
        analyzeNow(true);
      } catch (_) {
        // clipboard permission/focus limitation; ignore
      }
    }, 1200);
  }

  el('fen-input').value = START_FEN;
  drawBoard(START_FEN, []);
  renderEmpty('load engine, paste fen, analyze');
  wireUi();
  clipboardPoll();
  initEngine();
})();

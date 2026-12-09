// ==UserScript==
// @name         Mango Chess Assistant
// @namespace    mango.chess
// @version      2.1.0
// @description  Stockfish move suggestions on chess.com with control panel and play-best.
// @match        https://www.chess.com/*
// @grant        GM_xmlhttpRequest
// @grant        unsafeWindow
// @connect      cdn.jsdelivr.net
// @connect      unpkg.com
// @connect      cdnjs.cloudflare.com
// @run-at       document-idle
// ==/UserScript==

(() => {
  'use strict';

  // chess.com detects assistance tools; account action is on you.

  const CONFIG = {
    engine_urls: [
      'https://cdn.jsdelivr.net/npm/stockfish.js@10.0.2/stockfish.js',
      'https://unpkg.com/stockfish.js@10.0.2/stockfish.js',
      'https://cdnjs.cloudflare.com/ajax/libs/stockfish.js/10.0.2/stockfish.js',
    ],
    analysis_delay_ms: 300,
    poll_ms: 1500,
    arrow_colors: [
      'rgba(0, 200, 83, 0.88)',
      'rgba(255, 170, 0, 0.72)',
      'rgba(80, 140, 255, 0.58)',
      'rgba(200, 120, 255, 0.52)',
      'rgba(255, 90, 90, 0.48)',
    ],
    store_key: 'mango_chess_ui_v2',
  };

  const DEFAULTS = {
    depth: 18,
    multipv: 3,
    arrows: true,
    auto: true,
    panel_open: true,
    collapsed: false,
    x: null,
    y: null,
  };

  const state = {
    engine: null,
    ready: false,
    searching: false,
    discard_until_bestmove: false,
    pending_fen: null,
    stop_timeout: null,
    last_fen: '',
    last_best: null,
    lines: new Map(),
    debounce: null,
    settings: load_settings(),
  };

  function load_settings() {
    try {
      const raw = localStorage.getItem(CONFIG.store_key);
      const parsed = raw ? JSON.parse(raw) : {};
      return { ...DEFAULTS, ...parsed };
    } catch (_) {
      return { ...DEFAULTS };
    }
  }

  function save_settings(patch) {
    state.settings = { ...state.settings, ...patch };
    try {
      localStorage.setItem(CONFIG.store_key, JSON.stringify(state.settings));
    } catch (_) {}
  }

  function clamp(n, min, max) {
    return Math.max(min, Math.min(max, n));
  }

  function gm_fetch(url) {
    return new Promise((resolve, reject) => {
      const req = typeof GM_xmlhttpRequest === 'function'
        ? GM_xmlhttpRequest
        : (typeof GM !== 'undefined' && GM.xmlHttpRequest ? GM.xmlHttpRequest : null);
      if (!req) {
        reject(new Error('GM_xmlhttpRequest unavailable'));
        return;
      }
      req({
        method: 'GET',
        url,
        onload: (r) => (r.status >= 200 && r.status < 300
          ? resolve(r.responseText)
          : reject(new Error(`http ${r.status} ${url}`))),
        onerror: () => reject(new Error(`network ${url}`)),
        ontimeout: () => reject(new Error(`timeout ${url}`)),
        timeout: 20000,
      });
    });
  }

  function el(id) {
    return document.getElementById(id);
  }

  function set_status(text) {
    const node = el('mango-status');
    if (node) node.textContent = text;
  }

  function normalize_turn(value) {
    if (value === 'b' || value === 'black' || value === 2 || value === 'B') return 'b';
    return 'w';
  }

  function parse_info(line) {
    const out = { depth: 0, multipv: 1, score: null, pv: [], nodes: 0, nps: 0 };
    const tokens = line.split(/\s+/);
    for (let i = 1; i < tokens.length; i++) {
      const token = tokens[i];
      if (token === 'depth') out.depth = parseInt(tokens[++i], 10) || 0;
      else if (token === 'multipv') out.multipv = parseInt(tokens[++i], 10) || 1;
      else if (token === 'nodes') out.nodes = parseInt(tokens[++i], 10) || 0;
      else if (token === 'nps') out.nps = parseInt(tokens[++i], 10) || 0;
      else if (token === 'score') {
        const kind = tokens[++i];
        const val = parseInt(tokens[++i], 10) || 0;
        out.score = { kind, val };
      } else if (token === 'pv') {
        out.pv = tokens.slice(i + 1).filter(Boolean);
        break;
      }
    }
    return out;
  }

  function score_white(score, turn) {
    if (!score) return null;
    const sign = turn === 'b' ? -1 : 1;
    return { kind: score.kind, val: score.val * sign };
  }

  function format_score(score) {
    if (!score) return '--';
    if (score.kind === 'cp') {
      const value = (score.val / 100).toFixed(2);
      return score.val >= 0 ? `+${value}` : value;
    }
    if (score.kind === 'mate') {
      return score.val > 0 ? `M${score.val}` : `-M${Math.abs(score.val)}`;
    }
    return '--';
  }

  function eval_percent(white_score) {
    if (!white_score) return 50;
    if (white_score.kind === 'mate') return white_score.val > 0 ? 100 : 0;
    const cp = clamp(white_score.val, -1000, 1000);
    return 50 + 50 * (2 / (1 + Math.exp(-0.004 * cp)) - 1);
  }

  function format_move(uci) {
    if (!uci || uci.length < 4) return uci || '--';
    const from = uci.slice(0, 2);
    const to = uci.slice(2, 4);
    const promo = uci.length > 4 ? `=${uci[4].toUpperCase()}` : '';
    return `${from}-${to}${promo}`;
  }

  function format_nodes(n) {
    if (!n) return '--';
    if (n >= 1e9) return `${(n / 1e9).toFixed(1)}B`;
    if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
    if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
    return String(n);
  }

  function get_board() {
    return document.querySelector('wc-chess-board') || document.querySelector('chess-board');
  }

  function page_board() {
    try {
      const doc = unsafeWindow.document;
      return doc.querySelector('wc-chess-board') || doc.querySelector('chess-board');
    } catch (_) {
      return get_board();
    }
  }

  function root_of(board) {
    return board?.shadowRoot || board;
  }

  function fen_from_dom(board) {
    const piece_map = {
      wp: 'P', wn: 'N', wb: 'B', wr: 'R', wq: 'Q', wk: 'K',
      bp: 'p', bn: 'n', bb: 'b', br: 'r', bq: 'q', bk: 'k',
    };
    const root = root_of(board);
    const pieces = root.querySelectorAll('.piece');
    const grid = Array.from({ length: 8 }, () => Array(8).fill(null));

    for (const piece of pieces) {
      const classes = [...piece.classList];
      const piece_class = classes.find((c) => piece_map[c]);
      const square_class = classes.find((c) => /^square-[1-8][1-8]$/.test(c));
      if (!piece_class || !square_class) continue;
      const file = parseInt(square_class[7], 10) - 1;
      const rank = parseInt(square_class[8], 10) - 1;
      if (file < 0 || file > 7 || rank < 0 || rank > 7) continue;
      grid[7 - rank][file] = piece_map[piece_class];
    }

    let placement = '';
    for (let r = 0; r < 8; r++) {
      let empty = 0;
      for (let f = 0; f < 8; f++) {
        const cell = grid[r][f];
        if (!cell) {
          empty += 1;
          continue;
        }
        if (empty) {
          placement += String(empty);
          empty = 0;
        }
        placement += cell;
      }
      if (empty) placement += String(empty);
      if (r < 7) placement += '/';
    }
    return placement;
  }

  function turn_from_dom() {
    const ply_nodes = document.querySelectorAll(
      'wc-simple-move-list .node, .vertical-move-list [data-ply], .move-list [data-ply]'
    );
    if (ply_nodes.length > 0) return ply_nodes.length % 2 === 0 ? 'w' : 'b';
    return 'w';
  }

  function get_fen_from_game(game) {
    if (!game) return null;
    for (const fn of ['getFEN', 'fen', 'getFen']) {
      try {
        if (typeof game[fn] === 'function') {
          const value = game[fn]();
          if (typeof value === 'string' && value.includes('/')) return value.trim();
        }
      } catch (_) {}
    }
    return null;
  }

  function get_player_color() {
    try {
      const game = page_board()?.game;
      if (game && typeof game.getPlayingAs === 'function') {
        return normalize_turn(game.getPlayingAs());
      }
    } catch (_) {}
    return null;
  }

  function read_position() {
    const board = get_board();
    const pboard = page_board();
    if (!board) return null;

    let fen = get_fen_from_game(pboard?.game);
    if (!fen) {
      const placement = fen_from_dom(board);
      const turn = turn_from_dom();
      fen = `${placement} ${turn} - - 0 1`;
    }

    const parts = fen.split(/\s+/);
    if (parts.length === 1) fen = `${parts[0]} w - - 0 1`;
    else if (parts.length === 2) fen = `${parts[0]} ${parts[1]} - - 0 1`;
    else if (parts.length === 3) fen = `${parts[0]} ${parts[1]} ${parts[2]} - 0 1`;
    else if (parts.length === 4) fen = `${parts[0]} ${parts[1]} ${parts[2]} ${parts[3]} 0 1`;
    else if (parts.length === 5) fen = `${parts[0]} ${parts[1]} ${parts[2]} ${parts[3]} ${parts[4]} 1`;
    else fen = parts.slice(0, 6).join(' ');

    return { fen, board, turn: fen.split(/\s+/)[1] || 'w' };
  }

  function ensure_overlay(board) {
    const root = root_of(board);
    let svg = root.querySelector('#mango-overlay');
    if (svg) return svg;

    const position = getComputedStyle(board).position;
    if (position === 'static') board.style.position = 'relative';

    svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.id = 'mango-overlay';
    svg.setAttribute('viewBox', '0 0 100 100');
    svg.style.cssText = 'position:absolute;top:0;left:0;width:100%;height:100%;pointer-events:none;z-index:999;overflow:visible;';

    const defs = document.createElementNS('http://www.w3.org/2000/svg', 'defs');
    defs.innerHTML = CONFIG.arrow_colors.map((color, idx) => (
      `<marker id="mango-ah${idx}" markerWidth="4" markerHeight="4" refX="2.6" refY="2" orient="auto">` +
      `<polygon points="0 0,4 2,0 4" fill="${color}"></polygon></marker>`
    )).join('');
    svg.appendChild(defs);
    root.appendChild(svg);
    return svg;
  }

  function square_center(square, flipped) {
    const file = square.charCodeAt(0) - 97;
    const rank = parseInt(square[1], 10) - 1;
    let x = file;
    let y = 7 - rank;
    if (flipped) {
      x = 7 - x;
      y = 7 - y;
    }
    return { x: x * 12.5 + 6.25, y: y * 12.5 + 6.25 };
  }

  function clear_arrows(board) {
    if (!board) return;
    const svg = root_of(board).querySelector('#mango-overlay');
    if (!svg) return;
    [...svg.querySelectorAll('.mango-arrow')].forEach((node) => node.remove());
  }

  function draw_arrows(board, moves) {
    if (!board) return;
    const svg = ensure_overlay(board);
    [...svg.querySelectorAll('.mango-arrow')].forEach((node) => node.remove());
    if (!state.settings.arrows) return;

    const flipped = board.classList.contains('flipped');
    moves.slice(0, state.settings.multipv).forEach((uci, idx) => {
      if (!uci || uci.length < 4) return;
      const from = uci.slice(0, 2);
      const to = uci.slice(2, 4);
      if (!/^[a-h][1-8]$/.test(from) || !/^[a-h][1-8]$/.test(to)) return;

      const a = square_center(from, flipped);
      const b = square_center(to, flipped);
      const dx = b.x - a.x;
      const dy = b.y - a.y;
      const len = Math.hypot(dx, dy) || 1;
      const x1 = a.x + (dx / len) * 1.8;
      const y1 = a.y + (dy / len) * 1.8;
      const x2 = b.x - (dx / len) * 2.6;
      const y2 = b.y - (dy / len) * 2.6;

      const line = document.createElementNS('http://www.w3.org/2000/svg', 'line');
      line.setAttribute('class', 'mango-arrow');
      line.setAttribute('x1', String(x1));
      line.setAttribute('y1', String(y1));
      line.setAttribute('x2', String(x2));
      line.setAttribute('y2', String(y2));
      line.setAttribute('stroke', CONFIG.arrow_colors[idx] || CONFIG.arrow_colors[CONFIG.arrow_colors.length - 1]);
      line.setAttribute('stroke-width', idx === 0 ? '2.3' : '1.7');
      line.setAttribute('stroke-linecap', 'round');
      line.setAttribute('marker-end', `url(#mango-ah${Math.min(idx, CONFIG.arrow_colors.length - 1)})`);
      line.setAttribute('opacity', idx === 0 ? '1' : '0.88');
      svg.appendChild(line);
    });
  }

  function inject_styles() {
    if (el('mango-style')) return;
    const style = document.createElement('style');
    style.id = 'mango-style';
    style.textContent = `
      #mango-root { position: fixed; z-index: 2147483647; right: 16px; bottom: 16px; font-family: ui-monospace, Consolas, monospace; }
      #mango-fab {
        width: 42px; height: 42px; border-radius: 10px; border: 1px solid #3a3a34;
        background: #171714; color: #9fd39f; font: 700 16px ui-monospace, Consolas, monospace;
        cursor: pointer; box-shadow: 0 8px 24px rgba(0,0,0,.45); display: none;
      }
      #mango-fab:hover { background: #20201c; }
      #mango-panel {
        width: 340px; background: #171714; color: #eceae5; border: 1px solid #34342f;
        border-radius: 10px; box-shadow: 0 10px 30px rgba(0,0,0,.5); overflow: hidden;
      }
      #mango-panel.mango-hidden { display: none; }
      #mango-header {
        display: flex; align-items: center; justify-content: space-between; gap: 8px;
        padding: 10px 12px; background: #1d1d19; border-bottom: 1px solid #2d2d28; cursor: move; user-select: none;
      }
      .mango-title { font-size: 12px; font-weight: 700; letter-spacing: .06em; color: #9fd39f; text-transform: lowercase; }
      .mango-header-actions { display: flex; gap: 6px; }
      .mango-icon-btn {
        width: 24px; height: 24px; border: 1px solid #3a3a34; border-radius: 6px; background: #23231f;
        color: #bbb; cursor: pointer; font: 12px ui-monospace, Consolas, monospace; line-height: 1;
      }
      .mango-icon-btn:hover { color: #fff; background: #2a2a25; }
      #mango-body { padding: 10px 12px 12px; }
      #mango-body.mango-collapsed { display: none; }
      .mango-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 8px; }
      .mango-status { font-size: 11px; color: #888; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 180px; text-align: right; }
      .mango-evalbar { flex: 1; height: 10px; background: #2b2b27; border-radius: 999px; overflow: hidden; border: 1px solid #3a3a34; }
      #mango-evalfill { height: 100%; width: 50%; background: linear-gradient(90deg, #d8d8d0, #f3f3ef); transition: width 180ms linear; }
      #mango-evaltext { min-width: 62px; text-align: right; font-size: 20px; font-weight: 700; color: #f0efe8; }
      .mango-best { background: #1e1e1a; border: 1px solid #30302b; border-radius: 8px; padding: 8px 10px; margin-bottom: 8px; }
      .mango-best-label { font-size: 10px; color: #888; text-transform: uppercase; letter-spacing: .05em; margin-bottom: 2px; }
      #mango-bestmove { font-size: 18px; font-weight: 700; color: #9fd39f; }
      #mango-bestmeta { font-size: 11px; color: #999; margin-top: 2px; }
      #mango-lines { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; min-height: 54px; }
      .mango-line {
        display: grid; grid-template-columns: 18px 64px 1fr; gap: 8px; align-items: start;
        padding: 6px 8px; background: #1b1b18; border: 1px solid #2d2d28; border-radius: 7px;
        font-size: 11px; color: #cfcfc7;
      }
      .mango-line-idx { color: #888; }
      .mango-line-score { color: #f0efe8; font-weight: 700; }
      .mango-line-pv { color: #b8b8af; word-break: break-word; line-height: 1.35; }
      .mango-controls { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 8px; }
      .mango-control { background: #1b1b18; border: 1px solid #2d2d28; border-radius: 7px; padding: 7px 8px; }
      .mango-control label { display: flex; justify-content: space-between; font-size: 10px; color: #999; margin-bottom: 4px; text-transform: uppercase; letter-spacing: .04em; }
      .mango-control input[type="range"] { width: 100%; accent-color: #9fd39f; }
      .mango-toggles { display: flex; gap: 8px; margin-bottom: 10px; }
      .mango-toggle {
        flex: 1; display: flex; align-items: center; gap: 6px; font-size: 11px; color: #bbb;
        background: #1b1b18; border: 1px solid #2d2d28; border-radius: 7px; padding: 7px 8px;
      }
      .mango-toggle input { accent-color: #9fd39f; }
      .mango-actions { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; }
      .mango-btn {
        border: 1px solid #3a3a34; border-radius: 7px; background: #23231f; color: #ddd;
        font: 11px ui-monospace, Consolas, monospace; padding: 8px 6px; cursor: pointer;
      }
      .mango-btn:hover { background: #2a2a25; color: #fff; }
      .mango-btn.primary { background: #263326; border-color: #3f5a3f; color: #dff0df; }
      .mango-btn.primary:hover { background: #2d3f2d; }
      .mango-foot { margin-top: 8px; font-size: 10px; color: #777; line-height: 1.35; }
    `;
    document.head.appendChild(style);
  }

  function ensure_ui() {
    if (el('mango-root')) return;

    inject_styles();
    const root = document.createElement('div');
    root.id = 'mango-root';
    root.innerHTML = `
      <button id="mango-fab" title="mango chess">M</button>
      <div id="mango-panel">
        <div id="mango-header">
          <div class="mango-title">mango chess</div>
          <div class="mango-header-actions">
            <button class="mango-icon-btn" data-action="collapse" title="collapse">_</button>
            <button class="mango-icon-btn" data-action="close" title="hide">x</button>
          </div>
        </div>
        <div id="mango-body">
          <div class="mango-row">
            <div class="mango-evalbar"><div id="mango-evalfill"></div></div>
            <div id="mango-evaltext">--</div>
          </div>
          <div class="mango-row" style="margin-top:-2px;">
            <div style="font-size:11px;color:#888;">white eval</div>
            <div id="mango-status" class="mango-status">init</div>
          </div>
          <div class="mango-best">
            <div class="mango-best-label">best move</div>
            <div id="mango-bestmove">--</div>
            <div id="mango-bestmeta">waiting for board</div>
          </div>
          <div id="mango-lines"></div>
          <div class="mango-controls">
            <div class="mango-control">
              <label for="mango-depth"><span>depth</span><span id="mango-depth-val"></span></label>
              <input id="mango-depth" type="range" min="4" max="30" step="1">
            </div>
            <div class="mango-control">
              <label for="mango-multipv"><span>lines</span><span id="mango-multipv-val"></span></label>
              <input id="mango-multipv" type="range" min="1" max="5" step="1">
            </div>
          </div>
          <div class="mango-toggles">
            <label class="mango-toggle"><input id="mango-arrows" type="checkbox"> arrows</label>
            <label class="mango-toggle"><input id="mango-auto" type="checkbox"> auto</label>
          </div>
          <div class="mango-actions">
            <button id="mango-analyze" class="mango-btn primary">analyze</button>
            <button id="mango-play" class="mango-btn">play best</button>
            <button id="mango-copyfen" class="mango-btn">copy fen</button>
          </div>
          <div class="mango-foot">dom fallback can miss castling/en passant. assistance may be detected.</div>
        </div>
      </div>
    `;
    document.body.appendChild(root);

    const depth = el('mango-depth');
    const multipv = el('mango-multipv');
    const arrows = el('mango-arrows');
    const auto = el('mango-auto');

    depth.value = String(state.settings.depth);
    multipv.value = String(state.settings.multipv);
    arrows.checked = Boolean(state.settings.arrows);
    auto.checked = Boolean(state.settings.auto);
    el('mango-depth-val').textContent = String(state.settings.depth);
    el('mango-multipv-val').textContent = String(state.settings.multipv);

    apply_panel_state();
    wire_ui();
  }

  function apply_panel_state() {
    const root = el('mango-root');
    const panel = el('mango-panel');
    const fab = el('mango-fab');
    const body = el('mango-body');
    if (!root || !panel || !fab || !body) return;

    if (Number.isFinite(state.settings.x) && Number.isFinite(state.settings.y)) {
      root.style.left = `${clamp(state.settings.x, 8, window.innerWidth - 80)}px`;
      root.style.top = `${clamp(state.settings.y, 8, window.innerHeight - 60)}px`;
      root.style.right = 'auto';
      root.style.bottom = 'auto';
    }

    panel.classList.toggle('mango-hidden', !state.settings.panel_open);
    fab.style.display = state.settings.panel_open ? 'none' : 'block';
    body.classList.toggle('mango-collapsed', Boolean(state.settings.collapsed));
  }

  function wire_ui() {
    const header = el('mango-header');
    const panel = el('mango-panel');
    const fab = el('mango-fab');
    const root = el('mango-root');

    header.addEventListener('mousedown', (e) => {
      if (e.target.closest('button')) return;
      const rect = root.getBoundingClientRect();
      const offset_x = e.clientX - rect.left;
      const offset_y = e.clientY - rect.top;

      function on_move(ev) {
        const x = clamp(ev.clientX - offset_x, 8, window.innerWidth - 80);
        const y = clamp(ev.clientY - offset_y, 8, window.innerHeight - 60);
        root.style.left = `${x}px`;
        root.style.top = `${y}px`;
        root.style.right = 'auto';
        root.style.bottom = 'auto';
      }

      function on_up(ev) {
        document.removeEventListener('mousemove', on_move);
        document.removeEventListener('mouseup', on_up);
        const x = clamp(ev.clientX - offset_x, 8, window.innerWidth - 80);
        const y = clamp(ev.clientY - offset_y, 8, window.innerHeight - 60);
        save_settings({ x, y });
      }

      document.addEventListener('mousemove', on_move);
      document.addEventListener('mouseup', on_up);
    });

    panel.querySelector('[data-action="collapse"]').addEventListener('click', () => {
      save_settings({ collapsed: !state.settings.collapsed });
      apply_panel_state();
    });

    panel.querySelector('[data-action="close"]').addEventListener('click', () => {
      save_settings({ panel_open: false });
      apply_panel_state();
    });

    fab.addEventListener('click', () => {
      save_settings({ panel_open: true });
      apply_panel_state();
    });

    el('mango-depth').addEventListener('input', (e) => {
      const depth = clamp(parseInt(e.target.value, 10) || DEFAULTS.depth, 4, 30);
      el('mango-depth-val').textContent = String(depth);
      save_settings({ depth });
    });
    el('mango-depth').addEventListener('change', () => {
      force_analyze();
    });

    el('mango-multipv').addEventListener('input', (e) => {
      const multipv = clamp(parseInt(e.target.value, 10) || DEFAULTS.multipv, 1, 5);
      el('mango-multipv-val').textContent = String(multipv);
      save_settings({ multipv });
      state.lines.clear();
      render_lines();
    });
    el('mango-multipv').addEventListener('change', () => {
      force_analyze();
    });

    el('mango-arrows').addEventListener('change', (e) => {
      save_settings({ arrows: Boolean(e.target.checked) });
      const pos = read_position();
      if (!state.settings.arrows) clear_arrows(pos?.board);
      else render_lines();
    });

    el('mango-auto').addEventListener('change', (e) => {
      save_settings({ auto: Boolean(e.target.checked) });
      set_status(state.settings.auto ? 'auto' : 'manual');
      if (state.settings.auto) schedule_analysis();
    });

    el('mango-analyze').addEventListener('click', () => {
      force_analyze();
    });

    el('mango-play').addEventListener('click', () => {
      play_best_move();
    });

    el('mango-copyfen').addEventListener('click', async () => {
      const pos = read_position();
      const fen = pos?.fen || '';
      if (!fen) return;
      try {
        await navigator.clipboard.writeText(fen);
        set_status('fen copied');
      } catch (_) {
        const ta = document.createElement('textarea');
        ta.value = fen;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand('copy'); set_status('fen copied'); } catch (_) { set_status('copy failed'); }
        ta.remove();
      }
    });
  }

  async function fetch_engine_script() {
    let last_error = null;
    for (const url of CONFIG.engine_urls) {
      try {
        const text = await gm_fetch(url);
        if (text && text.length > 10000 && (text.includes('postMessage') || text.includes('Module'))) {
          return text;
        }
        last_error = new Error(`invalid engine payload ${url}`);
      } catch (err) {
        last_error = err;
      }
    }
    throw last_error || new Error('stockfish fetch failed; set CONFIG.engine_urls');
  }

  function create_worker(script_text) {
    try {
      const blob = new Blob([script_text], { type: 'application/javascript' });
      return new Worker(URL.createObjectURL(blob));
    } catch (_) {
      const url = 'data:application/javascript;charset=utf-8,' + encodeURIComponent(script_text);
      return new Worker(url);
    }
  }

  class Engine {
    constructor() {
      this.worker = null;
      this.listeners = new Set();
    }

    async init() {
      const script = await fetch_engine_script();
      this.worker = create_worker(script);
      this.worker.onmessage = (e) => this.on_message(e.data);
      this.worker.onerror = (e) => this.emit({ type: 'error', error: String(e.message || e) });
      this.send('uci');
    }

    send(cmd) {
      if (this.worker) this.worker.postMessage(cmd);
    }

    on_message(line) {
      if (typeof line !== 'string') line = String(line?.data ?? line ?? '');
      if (!line) return;

      if (line === 'uciok') {
        this.send('setoption name Threads value 1');
        this.send('setoption name Hash value 64');
        this.send('isready');
        return;
      }
      if (line === 'readyok') {
        this.send('ucinewgame');
        this.emit({ type: 'ready' });
        return;
      }
      if (line.startsWith('info ')) {
        this.emit({ type: 'info', ...parse_info(line) });
        return;
      }
      if (line.startsWith('bestmove ')) {
        const parts = line.split(/\s+/);
        const best = parts[1] && parts[1] !== '(none)' ? parts[1] : null;
        this.emit({ type: 'bestmove', best, ponder: parts[3] || null });
      }
    }

    emit(msg) {
      for (const fn of this.listeners) fn(msg);
    }

    on(fn) {
      this.listeners.add(fn);
      return () => this.listeners.delete(fn);
    }

    analyze(fen, depth, multipv) {
      this.send('stop');
      this.send(`setoption name MultiPV value ${multipv}`);
      this.send(`position fen ${fen}`);
      this.send(`go depth ${depth}`);
    }

    stop() {
      this.send('stop');
    }

    destroy() {
      try { this.send('quit'); } catch (_) {}
      try { this.worker?.terminate(); } catch (_) {}
      this.worker = null;
    }
  }

  function render_empty(message) {
    const evaltext = el('mango-evaltext');
    const fill = el('mango-evalfill');
    const bestmove = el('mango-bestmove');
    const bestmeta = el('mango-bestmeta');
    const lines = el('mango-lines');
    if (evaltext) evaltext.textContent = '--';
    if (fill) fill.style.width = '50%';
    if (bestmove) bestmove.textContent = '--';
    if (bestmeta) bestmeta.textContent = message || 'waiting for board';
    if (lines) lines.innerHTML = '';
  }

  function get_best_uci() {
    const entries = [...state.lines.entries()]
      .sort((a, b) => a[0] - b[0])
      .map(([, value]) => value);
    return entries[0]?.pv?.[0] || state.last_best || null;
  }

  function square_element(board, square) {
    if (!board || !/^[a-h][1-8]$/.test(square)) return null;
    const file = square.charCodeAt(0) - 96;
    const rank = parseInt(square[1], 10);
    const root = root_of(board);
    return root.querySelector(`.square-${file}${rank}`);
  }

  function dispatch_square_click(node) {
    const rect = node.getBoundingClientRect();
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    const common = {
      bubbles: true,
      cancelable: true,
      view: window,
      clientX: x,
      clientY: y,
      button: 0,
      buttons: 1,
    };
    const pointer = { ...common, pointerId: 1, pointerType: 'mouse', isPrimary: true, width: 1, height: 1, pressure: 0.5 };
    try { node.dispatchEvent(new PointerEvent('pointerdown', pointer)); } catch (_) { node.dispatchEvent(new MouseEvent('mousedown', common)); }
    try { node.dispatchEvent(new MouseEvent('mousedown', common)); } catch (_) {}
    try { node.dispatchEvent(new PointerEvent('pointerup', { ...pointer, buttons: 0, pressure: 0 })); } catch (_) { node.dispatchEvent(new MouseEvent('mouseup', { ...common, buttons: 0 })); }
    try { node.dispatchEvent(new MouseEvent('mouseup', { ...common, buttons: 0 })); } catch (_) {}
    try { node.dispatchEvent(new MouseEvent('click', { ...common, buttons: 0 })); } catch (_) {}
  }

  function pick_promotion(board, promotion, moving_color) {
    const wanted = ['q', 'r', 'b', 'n'].includes(promotion) ? promotion : 'q';
    const color = moving_color === 'b' ? 'b' : 'w';
    const root = root_of(board);
    const candidates = [
      ...root.querySelectorAll('.promotion-piece, [class*="promotion"] [class*="piece"], [data-piece]'),
      ...document.querySelectorAll('.promotion-piece, [class*="promotion"] [class*="piece"], [data-piece]'),
    ];
    const match = candidates.find((node) => {
      const cls = [...node.classList].map((c) => c.toLowerCase());
      const data = (node.getAttribute('data-piece') || '').toLowerCase();
      return cls.includes(`${color}${wanted}`) || data === `${color}${wanted}`;
    });
    if (match) {
      dispatch_square_click(match);
      return true;
    }
    return false;
  }

  function click_move(from, to, promotion, moving_color) {
    const board = get_board();
    if (!board) return false;
    const src = square_element(board, from);
    const dst = square_element(board, to);
    if (!src || !dst) return false;

    dispatch_square_click(src);
    setTimeout(() => {
      dispatch_square_click(dst);
      if (promotion) {
        setTimeout(() => pick_promotion(board, promotion, moving_color), 140);
      }
    }, 70);
    return true;
  }

  function play_best_move() {
    if (!state.ready) {
      set_status('engine not ready');
      return;
    }

    const uci = get_best_uci();
    if (!uci || uci.length < 4) {
      set_status('no move');
      return;
    }

    const pos = read_position();
    if (!pos) {
      set_status('no board');
      return;
    }

    const player = get_player_color();
    if (player && pos.turn !== player) {
      set_status('not your turn');
      return;
    }

    const from = uci.slice(0, 2);
    const to = uci.slice(2, 4);
    const promotion = uci.length > 4 ? uci[4].toLowerCase() : undefined;
    const moving_color = pos.turn;

    try {
      const pb = page_board();
      const game = pb?.game;
      if (game && typeof game.move === 'function') {
        const arg = promotion ? { from, to, promotion } : { from, to };
        const result = game.move(arg);
        if (result) {
          set_status(`played ${format_move(uci)}`);
          schedule_analysis();
          return;
        }
      }
    } catch (err) {
      console.warn('[mango] game.move failed', err);
    }

    const ok = click_move(from, to, promotion, moving_color);
    set_status(ok ? `played ${format_move(uci)}` : 'play failed');
    if (ok) setTimeout(schedule_analysis, 250);
  }

  function render_lines() {
    const pos = read_position();
    const turn = pos?.turn || 'w';
    const entries = [...state.lines.entries()]
      .sort((a, b) => a[0] - b[0])
      .map(([, value]) => value)
      .filter((entry) => entry.pv && entry.pv.length);

    if (!entries.length) {
      if (pos?.board) clear_arrows(pos.board);
      return;
    }

    const best = entries[0];
    const white = score_white(best.score, turn);
    const evaltext = el('mango-evaltext');
    const fill = el('mango-evalfill');
    const bestmove = el('mango-bestmove');
    const bestmeta = el('mango-bestmeta');
    const lines = el('mango-lines');

    if (evaltext) evaltext.textContent = format_score(white);
    if (fill) fill.style.width = `${eval_percent(white)}%`;
    if (bestmove) bestmove.textContent = format_move(best.pv[0] || state.last_best);
    if (bestmeta) {
      const player = get_player_color();
      const turn_label = turn === 'w' ? 'white to move' : 'black to move';
      const player_label = player ? `you ${player}` : 'side unknown';
      bestmeta.textContent = `depth ${best.depth} | ${turn_label} | ${player_label} | nodes ${format_nodes(best.nodes)}`;
    }

    if (lines) {
      lines.innerHTML = entries.map((entry, idx) => {
        const sw = score_white(entry.score, turn);
        const pv = entry.pv.slice(0, 6).map(format_move).join(' ');
        return '' +
          `<div class="mango-line">` +
            `<div class="mango-line-idx">${idx + 1}</div>` +
            `<div class="mango-line-score">${format_score(sw)}</div>` +
            `<div class="mango-line-pv">${pv || '--'}</div>` +
          `</div>`;
      }).join('');
    }

    if (pos?.board) {
      draw_arrows(pos.board, entries.map((entry) => entry.pv[0]).filter(Boolean));
    }
  }

  function start_search(fen) {
    state.searching = true;
    state.discard_until_bestmove = false;
    state.pending_fen = null;
    state.last_best = null;
    state.lines.clear();
    set_status('analyzing');
    state.engine.analyze(fen, state.settings.depth, state.settings.multipv);
  }

  function schedule_analysis() {
    clearTimeout(state.debounce);
    state.debounce = setTimeout(analyze_now, CONFIG.analysis_delay_ms);
  }

  function force_analyze() {
    state.last_fen = '';
    schedule_analysis();
  }

  function analyze_now() {
    if (!state.ready || !state.engine) return;
    if (!state.settings.auto && !state.last_fen) {
      // first manual bootstrapping allowed through force_analyze
    }
    const pos = read_position();
    if (!pos) {
      set_status('no board');
      render_empty('waiting for board');
      return;
    }
    if (!state.settings.auto && state.last_fen === pos.fen) return;
    if (pos.fen === state.last_fen) return;

    state.last_fen = pos.fen;
    if (state.searching) {
      state.pending_fen = pos.fen;
      state.discard_until_bestmove = true;
      state.lines.clear();
      clearTimeout(state.stop_timeout);
      state.stop_timeout = setTimeout(() => {
        if (!state.discard_until_bestmove) return;
        state.discard_until_bestmove = false;
        state.searching = false;
        const pending = state.pending_fen;
        state.pending_fen = null;
        const cur = read_position();
        if (pending && cur && cur.fen === pending) start_search(pending);
        else schedule_analysis();
      }, 1500);
      state.engine.stop();
      return;
    }

    start_search(pos.fen);
  }

  function wire_engine(engine) {
    engine.on((msg) => {
      if (msg.type === 'ready') {
        state.ready = true;
        const player = get_player_color();
        set_status(player ? `ready | you ${player}` : 'ready');
        if (state.settings.auto) schedule_analysis();
        return;
      }

      if (msg.type === 'info' && msg.pv && msg.pv.length) {
        if (state.discard_until_bestmove || !state.searching) return;
        if ((msg.multipv || 1) > state.settings.multipv) return;
        state.lines.set(msg.multipv || 1, msg);
        render_lines();
        return;
      }

      if (msg.type === 'bestmove') {
        clearTimeout(state.stop_timeout);
        if (state.discard_until_bestmove) {
          state.discard_until_bestmove = false;
          state.searching = false;
          const pending = state.pending_fen;
          state.pending_fen = null;
          const cur = read_position();
          if (pending && cur && cur.fen === pending) start_search(pending);
          else if (state.settings.auto) schedule_analysis();
          return;
        }

        state.searching = false;
        state.last_best = msg.best;
        const player = get_player_color();
        set_status(player ? `ready | you ${player}` : 'ready');

        if (!msg.best) {
          render_empty('no legal move');
          const pos = read_position();
          if (pos?.board) clear_arrows(pos.board);
        } else {
          render_lines();
        }
        return;
      }

      if (msg.type === 'error') {
        clearTimeout(state.stop_timeout);
        state.searching = false;
        state.discard_until_bestmove = false;
        state.pending_fen = null;
        set_status('engine error');
        render_empty(String(msg.error || 'engine error'));
        console.error('[mango]', msg.error);
      }
    });
  }

  function watch() {
    const observer = new MutationObserver(() => {
      if (state.settings.auto) schedule_analysis();
    });
    observer.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['class'],
    });
    setInterval(() => {
      if (state.settings.auto) schedule_analysis();
    }, CONFIG.poll_ms);
    window.addEventListener('resize', () => {
      if (!Number.isFinite(state.settings.x) || !Number.isFinite(state.settings.y)) return;
      const x = clamp(state.settings.x, 8, window.innerWidth - 80);
      const y = clamp(state.settings.y, 8, window.innerHeight - 60);
      if (x !== state.settings.x || y !== state.settings.y) save_settings({ x, y });
      apply_panel_state();
    });
    window.addEventListener('beforeunload', () => {
      try { state.engine?.destroy(); } catch (_) {}
    });
  }

  async function init() {
    ensure_ui();
    render_empty('loading engine');
    set_status('loading engine');
    try {
      state.engine = new Engine();
      wire_engine(state.engine);
      await state.engine.init();
    } catch (err) {
      set_status('engine failed');
      render_empty(String(err?.message || err));
      console.error('[mango]', err);
      return;
    }
    watch();
    if (state.settings.auto) schedule_analysis();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init, { once: true });
  } else {
    init();
  }
})();

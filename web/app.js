// Chess Coach front end. The server is the source of truth: every move is sent to the
// backend, validated with python-chess, and the board re-renders from the server's state.
import { Chessground } from './vendor/chessground.min.js';

const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const LEVEL_NAMES = { 0: 'Newcomer', 1: 'Beginner', 2: 'Casual' };
const levelName = (n) => LEVEL_NAMES[n] ?? `Stockfish level ${n}`;
const GLYPH = { white: { p: '♙', n: '♘', b: '♗', r: '♖', q: '♕' }, black: { p: '♟', n: '♞', b: '♝', r: '♜', q: '♛' } };
const VAL = { p: 1, n: 3, b: 3, r: 5, q: 9 };
const PROMO = ['queen', 'rook', 'bishop', 'knight'];

const settings = Object.assign(
  { autoQueen: true, showEval: false, sound: true, color: 'white', level: 1, opponent: 'engine' },
  JSON.parse(localStorage.getItem('cc.settings') || '{}'),
);
const saveSettings = () => localStorage.setItem('cc.settings', JSON.stringify(settings));

let S = null;                // latest game snapshot from the server
let flipped = false;
let viewing = null;          // {fen, arrow} when looking at a review position
let hint = { key: null, level: 0, data: null };
let localNotes = [];         // client-only notes (hints) for the current position
let reveal = { threat: false, answer: false };
let waitingTimer = null;
let lessonsCache = [];

// ------------------------------------------------------------------ board
const cg = Chessground($('#board'), {
  coordinates: true,
  animation: { enabled: true, duration: 220 },
  highlight: { lastMove: true, check: true },
  movable: { free: false, showDests: true, events: { after: onUserMove } },
  draggable: { enabled: true, showGhost: true },
  selectable: { enabled: true },
  premovable: { enabled: false },
  drawable: { enabled: true, visible: true },
});
new ResizeObserver(() => cg.redrawAll()).observe($('#board'));

function toDests(obj) {
  const m = new Map();
  for (const [k, v] of Object.entries(obj || {})) m.set(k, v);
  return m;
}

function orientation() {
  const base = S?.user_color || 'white';
  return flipped ? (base === 'white' ? 'black' : 'white') : base;
}

function shapes() {
  const out = [];
  if (viewing) {
    if (viewing.arrow) out.push({ orig: viewing.arrow[0], dest: viewing.arrow[1], brush: 'green' });
    if (viewing.played) out.push({ orig: viewing.played[0], dest: viewing.played[1], brush: 'red' });
    return out;
  }
  if (!S) return out;
  if (hint.key === hintKey() && hint.data) {
    if (hint.data.arrow) out.push({ orig: hint.data.arrow[0], dest: hint.data.arrow[1], brush: 'yellow' });
    else if (hint.data.square) out.push({ orig: hint.data.square, brush: 'yellow' });
  }
  if (S.retry && reveal.threat && S.retry.threat_uci) {
    out.push({ orig: S.retry.threat_uci.slice(0, 2), dest: S.retry.threat_uci.slice(2, 4), brush: 'red' });
  }
  if (S.retry && reveal.answer && S.retry.best_uci) {
    out.push({ orig: S.retry.best_uci.slice(0, 2), dest: S.retry.best_uci.slice(2, 4), brush: 'green' });
  }
  const arrow = S.lesson?.arrow || S.puzzle?.arrow;
  if (arrow && (S.status === 'lesson_failed' && reveal.answer || S.status === 'puzzle_done')) {
    out.push({ orig: arrow[0], dest: arrow[1], brush: 'green' });
  }
  return out;
}

function renderBoard() {
  if (viewing) {
    cg.set({ fen: viewing.fen, orientation: orientation(), lastMove: undefined, check: false,
             movable: { color: undefined, dests: new Map() }, turnColor: viewing.turn });
    cg.setAutoShapes(shapes());
    return;
  }
  if (!S) return;
  const mine = S.your_turn ? S.user_color : undefined;
  cg.set({
    fen: S.fen,
    orientation: orientation(),
    turnColor: S.turn,
    lastMove: S.last_move || undefined,
    check: S.in_check ? S.turn : false,
    movable: { color: mine, dests: toDests(S.dests) },
  });
  cg.setAutoShapes(shapes());
}

// ------------------------------------------------------------------ moves
async function onUserMove(orig, dest) {
  if (!S) return;
  const piece = cg.state.pieces.get(dest);
  let promo = '';
  if (piece?.role === 'pawn' && (dest[1] === '8' || dest[1] === '1')) {
    promo = settings.autoQueen ? 'q' : await choosePromotion(S.user_color);
  }
  await send('/api/move', { uci: orig + dest + promo, epoch: S.epoch, ply: S.ply });
}

function choosePromotion(color) {
  return new Promise((resolve) => {
    const box = $('#promo');
    box.innerHTML = '<div class="choices">' + PROMO.map((r) =>
      `<button data-r="${r}" aria-label="${r}"><piece class="${r} ${color}"></piece></button>`).join('') + '</div>';
    box.classList.remove('hidden');
    box.onclick = (e) => {
      const b = e.target.closest('button');
      const role = b ? b.dataset.r : 'queen';
      box.classList.add('hidden');
      resolve({ queen: 'q', rook: 'r', bishop: 'b', knight: 'n' }[role]);
    };
  });
}

// ------------------------------------------------------------------ server I/O
async function api(path, body, method) {
  const opts = { method: method || (body === undefined ? 'GET' : 'POST'), headers: {} };
  if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  const r = await fetch(path, opts);
  const ct = r.headers.get('content-type') || '';
  const data = ct.includes('json') ? await r.json() : await r.text();
  if (!r.ok) throw Object.assign(new Error(data.message || 'Request failed'), { data, status: r.status });
  return data;
}

async function send(path, body) {
  try {
    const res = await api(path, body);
    if (res && res.game !== undefined) apply(res);
    return res;
  } catch (e) {
    if (e.status !== 409) toast(e.message, true);
    await refresh();
  }
}

async function refresh() {
  try { apply(await api('/api/state')); } catch (e) { /* server down: ws reconnect handles it */ }
}

let ws, wsDelay = 500;
function connect() {
  ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  ws.onopen = () => { wsDelay = 500; };
  ws.onmessage = (m) => {
    const msg = JSON.parse(m.data);
    if (msg.type === 'pong') return;
    if (msg.event) onEvent(msg.event);
    if (msg.state) apply(msg.state);
  };
  ws.onclose = () => {
    setPill('Reconnecting…');
    setTimeout(connect, wsDelay);
    wsDelay = Math.min(wsDelay * 2, 5000);
  };
}
setInterval(() => ws?.readyState === 1 && ws.send('ping'), 25000);

function onEvent(ev) {
  const d = ev.data || {};
  if (ev.type === 'user_move' || ev.type === 'opponent_move') sound(d.san?.includes('x') ? 'capture' : 'move');
  if (ev.type === 'game_over') sound('end');
  if (ev.type === 'lesson_result' || ev.type === 'puzzle_result') sound(d.success ? 'good' : 'bad');
  if (ev.type === 'retry_offered') sound('bad');
  if (['new_game', 'lesson_started', 'puzzle_started'].includes(ev.type)) { viewing = null; localNotes = []; $('#reviewBody').dataset.loaded = ''; }
}

// ------------------------------------------------------------------ rendering
function apply(state) {
  if (state.error && !state.game) { renderEngineMissing(state.error); return; }
  if (!state.game) { if (!apply.started) { apply.started = true; startGame(); } return; }
  const prevKey = S ? `${S.id}:${S.epoch}:${S.ply}:${S.status}` : null;
  S = state.game;
  const key = `${S.id}:${S.epoch}:${S.ply}:${S.status}`;
  if (key !== prevKey) {
    reveal = { threat: false, answer: false };
    if (S.status !== 'retry' && S.status !== 'lesson_failed') reveal.answer = false;
  }
  if (hint.key !== hintKey()) { hint = { key: null, level: 0, data: null }; localNotes = localNotes.filter((n) => n.key === hintKey()); }
  renderBoard();
  renderBars();
  renderStatus();
  renderBanner();
  renderComments();
  renderMoves();
  renderEval();
  renderButtons();
}

function hintKey() { return S ? `${S.id}:${S.epoch}:${S.ply}` : null; }

function setPill(text, cls = '') {
  const p = $('#statusPill');
  p.textContent = text;
  p.className = 'pill ' + cls;
}

function renderStatus() {
  const s = S;
  if (s.mode === 'lesson') setPill(s.status === 'lesson_done' ? 'Lesson solved' : 'Lesson', s.status === 'lesson_done' ? 'over' : 'turn');
  else if (s.mode === 'puzzle') setPill(s.status === 'puzzle_done' ? 'Practice done' : 'Practice: your move', 'turn');
  else if (s.status === 'over') setPill(resultText(), 'over');
  else if (s.status === 'retry') setPill('Take a second look');
  else if (s.your_turn) setPill(s.in_check ? 'Check! Your move' : 'Your move', 'turn');
  else if (s.waiting_for_claude) setPill('Claude is thinking…');
  else setPill(`${s.opponent === 'claude' ? 'Claude' : 'Stockfish'} is thinking…`);
  const pres = $('#claudePresence');
  pres.classList.toggle('on', !!s.claude_connected);
  pres.querySelector('span').textContent = s.claude_connected ? 'Claude connected' : 'Claude offline';
}

function resultText() {
  if (!S.result) return 'Game over';
  if (S.result === '1/2-1/2') return `Draw · ${S.termination}`;
  const youWon = (S.result === '1-0') === (S.user_color === 'white');
  return youWon ? 'You won!' : 'You lost';
}

function renderBars() {
  const youTop = orientation() !== S.user_color;
  const opp = S.user_color === 'white' ? 'black' : 'white';
  const oppIsClaude = S.opponent === 'claude';
  const oppName = S.mode === 'lesson' ? 'Lesson' : S.mode === 'puzzle' ? 'Practice' : oppIsClaude ? 'Claude' : 'Stockfish';
  $('#oppName').textContent = oppName;
  $('#oppSub').textContent = S.mode === 'game' ? `${S.level_name} · ${opp}` : (S.title || '');
  const av = $('#oppAvatar');
  av.textContent = oppIsClaude && S.mode === 'game' ? 'C' : 'S';
  av.classList.toggle('claude', oppIsClaude && S.mode === 'game');
  $('#youSub').textContent = S.user_color[0].toUpperCase() + S.user_color.slice(1);
  // bars swap when the board is flipped
  const bottom = $('#barBottom'), top = $('#barTop');
  const col = $('.board-col');
  const after = $('.toolbar');
  if (youTop) { col.insertBefore(bottom, $('.board-area')); col.insertBefore(top, after); }
  else { col.insertBefore(top, $('.board-area')); col.insertBefore(bottom, after); }
  const miss = S.material.missing;
  const capturedBy = (side) => {  // pieces that `side` has captured
    const other = side === 'white' ? 'black' : 'white';
    return miss[other].slice().sort((a, b) => VAL[a] - VAL[b]).map((p) => GLYPH[other][p]).join('');
  };
  if (S.mode !== 'game') { $('#capBottom').innerHTML = ''; $('#capTop').innerHTML = ''; return; }
  const bal = S.material.balance_for_you;
  $('#capBottom').innerHTML = capturedBy(S.user_color) + (bal > 0 ? `<span class="diff">+${bal}</span>` : '');
  $('#capTop').innerHTML = capturedBy(opp) + (bal < 0 ? `<span class="diff">+${-bal}</span>` : '');
}

function renderEval() {
  const bar = $('#evalbar');
  bar.classList.toggle('hidden', !settings.showEval || !S.eval || S.mode !== 'game');
  if (!S.eval) return;
  const pct = S.eval.win_pct_white;
  const fill = $('#evalfill');
  bar.classList.toggle('flipped', orientation() === 'black');
  fill.style.height = `${pct}%`;
  $('#evaltext').textContent = S.eval.white;
}

function renderButtons() {
  $('#btnUndo').disabled = !S.can_undo || S.mode !== 'game';
  $('#btnHint').disabled = !S.your_turn;
  $('#hintDots').innerHTML = [1, 2, 3].map((i) => `<i class="${hint.key === hintKey() && hint.level >= i ? 'on' : ''}"></i>`).join('');
}

function esc(t) { return String(t ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }
// light markdown: **bold** and `code`
function md(t) { return esc(t).replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').replace(/`(.+?)`/g, '<code>$1</code>'); }

function banner(html, cls = '') {
  const b = $('#banner');
  if (!html) { b.classList.add('hidden'); b.innerHTML = ''; return; }
  if (b.dataset.html !== html + cls) { b.innerHTML = html; b.dataset.html = html + cls; }
  b.className = 'banner ' + cls;
}

function renderBanner() {
  clearTimeout(waitingTimer);
  if (viewing) {
    banner(`<div class="eyebrow">Review</div><h3>${esc(viewing.title)}</h3><p>${esc(viewing.text || '')}</p>
      <div class="row"><button class="primary small" data-act="back">Back to game</button></div>`, 'lesson');
    return;
  }
  const s = S;
  if (s.status === 'retry' && s.retry) {
    const r = s.retry;
    const detail = Object.values(r.details || {})[0];
    banner(`<div class="eyebrow">${esc(r.label)}</div>
      <h3>Hold on: ${esc(r.san)} ${r.label === 'blunder' ? 'loses something big' : 'is a mistake'}.</h3>
      <p>What does your opponent want to do now? Look for checks, captures and threats.</p>
      ${reveal.threat ? `<div class="detail">${esc(detail || `The threat is ${r.threat_san}.`)}</div>` : ''}
      ${reveal.answer ? `<div class="detail">A better move was <b>${esc(r.best_san)}</b>.</div>` : ''}
      <div class="row">
        <button class="primary small" data-act="takeback">Take back</button>
        ${reveal.threat ? (reveal.answer ? '' : '<button class="ghost small" data-act="answer">Show better move</button>')
                        : '<button class="ghost small" data-act="threat">Show the threat</button>'}
        <button class="ghost small" data-act="playon">Play on</button>
      </div>`, 'warn');
    return;
  }
  if (s.mode === 'lesson' && s.lesson) {
    const L = s.lesson;
    const prog = Array.from({ length: L.total }, (_, i) => `<i class="${i < L.index ? 'done' : i === L.index ? 'cur' : ''}"></i>`).join('');
    let body = `<div class="eyebrow">Lesson · ${esc(L.title)}</div><div class="progress">${prog}</div>
      <p class="task">${esc(L.task)}</p>`;
    let cls = 'lesson';
    if (L.index === 0 && s.ply === 0 && s.status === 'playing') body += `<p>${esc(L.intro)}</p>`;
    if (s.status === 'lesson_done') {
      cls = 'good';
      const last = L.index + 1 >= L.total;
      body += `<div class="detail">${md(L.message)}</div><div class="row">
        ${last ? '<button class="primary small" data-act="lessons">Choose next lesson</button>' : '<button class="primary small" data-act="next">Next position</button>'}
        <button class="ghost small" data-act="retry-lesson">Do it again</button></div>`;
    } else if (s.status === 'lesson_failed') {
      cls = 'warn';
      body += `<div class="detail">${md(L.message)}</div><div class="row">
        <button class="primary small" data-act="retry-lesson">Try again</button>
        ${L.arrow && !reveal.answer ? '<button class="ghost small" data-act="answer">Show a good move</button>' : ''}</div>`;
    }
    banner(body, cls);
    return;
  }
  if (s.mode === 'puzzle' && s.puzzle) {
    const P = s.puzzle;
    let body = `<div class="eyebrow">Practice · from your games</div>
      <p class="task">Find the best move${P.played_san ? `. Last time you played <b>${esc(P.played_san)}</b> here` : ''}.</p>`;
    let cls = 'lesson';
    if (s.status === 'puzzle_done') {
      cls = P.success ? 'good' : 'warn';
      body += `<div class="detail">${esc(P.message)}</div><div class="row">
        <button class="primary small" data-act="practice">Next puzzle</button>
        <button class="ghost small" data-act="new">New game</button></div>`;
    }
    banner(body, cls);
    return;
  }
  if (s.status === 'over') {
    banner(`<div class="eyebrow">Game over</div><h3>${esc(resultText())}</h3>
      <p>${esc(s.termination ? 'By ' + s.termination + '.' : '')} Every game is a lesson. See where it turned.</p>
      <div class="row"><button class="primary small" data-act="review">Review game</button>
      <button class="ghost small" data-act="new">New game</button></div>`, 'good');
    return;
  }
  if (s.waiting_for_claude) {
    const since = Date.now() - (s.waiting_seconds || 0) * 1000;
    const draw = () => {
      const secs = Math.round((Date.now() - since) / 1000);
      const late = secs >= 15;
      banner(`<div class="eyebrow">Claude's move</div>
        <p>${s.claude_connected ? 'Claude is choosing a move…' : 'Waiting for Claude. Ask it in Claude Code: <b>"your move"</b>.'}</p>
        ${late ? '<div class="row"><button class="ghost small" data-act="engine">Let Stockfish move instead</button></div>' : ''}`, 'lesson');
      if (!late) waitingTimer = setTimeout(draw, 1000);
    };
    draw();
    return;
  }
  banner('');
}

function renderComments() {
  const list = $('#comments');
  const items = (S.comments || []).map((c) => ({ ...c, kind: c.author })).concat(localNotes.map((n) => ({ ...n, kind: 'hint' })));
  items.sort((a, b) => a.ts - b.ts);
  const sig = items.map((c) => c.ts + c.text).join('|') + S.claude_connected + S.id;
  if (list.dataset.sig === sig) return;
  list.dataset.sig = sig;
  let html = '';
  if (!items.length || (S.ply === 0 && S.mode === 'game' && items.every((c) => c.kind === 'system'))) html += welcome();
  for (const c of items) {
    const who = { claude: ['C', 'Claude'], coach: ['♜', 'Stockfish note'], hint: ['?', 'Hint'], system: ['', ''] }[c.kind] || ['•', c.kind];
    const ply = c.ply ? `after ${moveLabel(c.ply)}` : '';
    html += `<li class="c ${c.kind}"><span class="avatar ${c.kind === 'claude' ? 'claude' : ''}">${who[0]}</span>
      <div class="bubble">${who[1] ? `<div class="meta">${who[1]}${ply ? ' · ' + ply : ''}</div>` : ''}${md(c.text)}</div></li>`;
  }
  list.innerHTML = html;
  const body = $('#tab-coach');
  body.scrollTop = body.scrollHeight;
}

function moveLabel(ply) {
  const m = S.moves.find((x) => x.ply === ply);
  return m ? `${m.no.replace('...', '…')}${m.san}` : `move ${Math.ceil(ply / 2)}`;
}

function welcome() {
  if (S.mode !== 'game') return '';
  return `<li class="welcome"><h3>Welcome to the board</h3>
    You're playing <b>${S.user_color}</b> against <b>${S.opponent === 'claude' ? 'Claude' : 'Stockfish (' + esc(S.level_name) + ')'}</b>.
    Drag or tap a piece to move. When a move goes wrong, the game pauses so you can find the problem yourself.
    <br><br>${S.claude_connected ? 'Claude is connected and will comment on your moves here.'
      : 'To get Claude as your coach, open Claude Code in this project and say: <code>Let\'s play, I\'m white, skill 1</code>.'}</li>`;
}

function renderMoves() {
  const moves = S.moves;
  $('#movesEmpty').classList.toggle('hidden', moves.length > 0);
  const cell = (m, i) => m ? `<span class="mv lab-${m.label || ''} ${i === moves.length - 1 ? 'latest' : ''}">${esc(m.san)}<span class="sym">${esc(m.symbol || '')}</span></span>` : '';
  const rows = [];
  let i = 0;
  if (moves.length && moves[0].no.endsWith('...')) {  // the game started with Black to move
    rows.push(`<tr><td class="n">${parseInt(moves[0].no)}.</td><td class="m">…</td><td class="m">${cell(moves[0], 0)}</td></tr>`);
    i = 1;
  }
  for (; i < moves.length; i += 2) {
    rows.push(`<tr><td class="n">${parseInt(moves[i].no)}.</td><td class="m">${cell(moves[i], i)}</td><td class="m">${cell(moves[i + 1], i + 1)}</td></tr>`);
  }
  $('#moveRows').innerHTML = rows.join('');
  const body = $('#tab-moves');
  body.scrollTop = body.scrollHeight;
}

function renderEngineMissing(text) {
  setPill('Stockfish missing', 'over');
  banner(`<div class="eyebrow">Setup needed</div><h3>Stockfish isn't installed</h3><pre style="white-space:pre-wrap;font-size:12px">${esc(text)}</pre>`, 'warn');
}

// ------------------------------------------------------------------ review tab
async function loadReview() {
  const body = $('#reviewBody');
  body.innerHTML = '<p class="empty">Analysing…</p>';
  let r;
  try {
    r = await api('/api/review' + (S && S.mode === 'game' ? `?game_id=${S.id}` : ''));
  } catch (e) {
    body.innerHTML = `<p class="empty">${esc(e.message)}</p>`;
    return;
  }
  body.dataset.loaded = '1';
  const counts = r.counts || {};
  const chips = ['best', 'good', 'inaccuracy', 'mistake', 'blunder'].filter((k) => counts[k])
    .map((k) => `<span class="chip ${k}">${counts[k]} ${k}</span>`).join('');
  const acc = r.accuracy ?? 0;
  let html = `<div class="score"><div class="ring" style="--p:${acc}"><span>${r.accuracy == null ? '–' : Math.round(acc)}</span></div>
    <div><h3>${r.result ? esc(r.result) : 'Game in progress'}</h3><p>Accuracy · ${r.your_moves} moves · ${r.hints_used} hints · ${r.takebacks} take-backs</p>
    <div class="chips">${chips || '<span class="chip good">no moves yet</span>'}</div></div></div>`;
  if (r.worst_moves.length) {
    html += '<div class="section-title">Turning points</div>';
    r.worst_moves.forEach((w, i) => {
      html += `<div class="card" data-i="${i}"><div class="top"><span class="mvbig">${esc(w.move)}</span>
        <span class="chip ${w.classification}">${w.classification}</span></div>
        <div class="better">Better: <b>${esc(w.better_move || '?')}</b> <span class="swing">· eval ${esc(w.eval_swing)}</span></div>
        <div class="chips" style="margin-top:6px"><span class="chip concept">${esc(w.concept)}</span></div>
        ${w.explanation ? `<p>${esc(w.explanation)}</p>` : ''}</div>`;
    });
  } else {
    html += '<p class="empty">No mistakes worth flagging. Nice!</p>';
  }
  if (r.recurring_patterns.length) {
    html += '<div class="section-title">Patterns across your games</div>';
    html += r.recurring_patterns.map((p) => `<div class="pattern"><span>${esc(p.concept)}</span><small>${p.count}× in ${p.games} game${p.games > 1 ? 's' : ''}</small></div>`).join('');
  }
  html += `<div class="section-title">Focus for your next game</div><div class="focus">${esc(r.focus_next_game)}</div>`;
  body.innerHTML = html;
  $$('#reviewBody .card').forEach((card) => card.addEventListener('click', () => {
    const w = r.worst_moves[Number(card.dataset.i)];
    const fen = w.fen;
    viewing = {
      fen, turn: fen.includes(' w ') ? 'white' : 'black', title: `${w.move} (${w.classification})`,
      text: `Red: what you played. Green: ${w.better_move}. ${w.explanation || ''}`,
      arrow: w.better_uci ? [w.better_uci.slice(0, 2), w.better_uci.slice(2, 4)] : null,
      played: w.played_uci ? [w.played_uci.slice(0, 2), w.played_uci.slice(2, 4)] : null,
    };
    renderBoard(); renderBanner();
  }));
}

function leaveView() {
  viewing = null;
  renderBoard(); renderBanner();
}

// ------------------------------------------------------------------ actions
async function startGame(opts = {}) {
  const body = { color: opts.color || settings.color, level: opts.level ?? settings.level, opponent: opts.opponent || settings.opponent };
  localNotes = [];
  viewing = null;
  $('#reviewBody').innerHTML = '<p class="empty">Finish a game (or press Refresh) to see your review.</p>';
  await send('/api/new_game', body);
  switchTab('coach');
}

async function askHint() {
  if (!S?.your_turn) return;
  const key = hintKey();
  const level = hint.key === key ? Math.min(3, hint.level + 1) : 1;
  try {
    const h = await api(`/api/hint?level=${level}`);
    hint = { key, level, data: h };
    localNotes = localNotes.filter((n) => n.key === key);
    localNotes.push({ key, text: `${level}/3 · ${h.text}`, ts: Date.now() / 1000 });
    renderBoard(); renderComments(); renderButtons();
    switchTab('coach');
  } catch (e) { toast(e.message, true); }
}

async function copyPgn() {
  try {
    const pgn = await api('/api/pgn');
    await navigator.clipboard.writeText(pgn);
    toast('PGN copied to clipboard');
  } catch (e) {
    toast('Could not copy the PGN. Your browser may block clipboard access.', true);
  }
}

async function loadLessons() {
  try { lessonsCache = await api('/api/lessons'); } catch { lessonsCache = []; }
  $('#lessonMenu').innerHTML = lessonsCache.map((l, i) =>
    `<button role="menuitem" data-id="${l.id}"><span class="num">${i + 1}</span><span><b>${esc(l.title)}</b><small>${l.positions} position${l.positions > 1 ? 's' : ''} · ${esc(l.concept)}</small></span></button>`).join('');
}

async function practice() {
  const res = await send('/api/puzzles/next');
  if (res && res.puzzle === null) toast(res.message);
  updateDue();
}

async function updateDue() {
  try {
    const st = await api('/api/puzzles/stats');
    const b = $('#dueBadge');
    b.textContent = st.due;
    b.classList.toggle('hidden', !st.due);
  } catch { /* ignore */ }
}

function switchTab(name) {
  $$('.tab').forEach((t) => t.classList.toggle('active', t.dataset.tab === name));
  $$('.tab-body').forEach((b) => b.classList.toggle('hidden', b.id !== `tab-${name}`));
  if (name === 'review' && !$('#reviewBody').dataset.loaded) loadReview();
}

let toastTimer;
function toast(text, err = false) {
  const t = $('#toast');
  t.textContent = text;
  t.className = 'toast show' + (err ? ' err' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), 3200);
}

// tiny synthesized sounds (no audio files)
let actx;
function sound(kind) {
  if (!settings.sound) return;
  try {
    actx = actx || new (window.AudioContext || window.webkitAudioContext)();
    const t = actx.currentTime;
    const tone = (freq, dur, type = 'triangle', gain = 0.12, delay = 0) => {
      const o = actx.createOscillator(), g = actx.createGain();
      o.type = type; o.frequency.setValueAtTime(freq, t + delay);
      g.gain.setValueAtTime(gain, t + delay); g.gain.exponentialRampToValueAtTime(0.0001, t + delay + dur);
      o.connect(g).connect(actx.destination); o.start(t + delay); o.stop(t + delay + dur);
    };
    if (kind === 'move') tone(520, 0.07);
    else if (kind === 'capture') { tone(300, 0.09, 'triangle', 0.16); tone(180, 0.12, 'sine', 0.1, 0.02); }
    else if (kind === 'good') { tone(660, 0.12, 'sine', 0.1); tone(880, 0.18, 'sine', 0.1, 0.1); }
    else if (kind === 'bad') { tone(330, 0.14, 'sine', 0.1); tone(247, 0.2, 'sine', 0.1, 0.12); }
    else if (kind === 'end') { tone(523, 0.15, 'sine', 0.1); tone(659, 0.15, 'sine', 0.1, 0.12); tone(784, 0.3, 'sine', 0.1, 0.24); }
  } catch { /* audio not available */ }
}

// ------------------------------------------------------------------ wiring
$('#btnNew').onclick = openNewGame;
$('#btnUndo').onclick = () => send('/api/undo', {});
$('#btnHint').onclick = askHint;
$('#btnFlip').onclick = () => { flipped = !flipped; renderBoard(); renderBars(); renderEval(); };
$('#btnPgn').onclick = copyPgn;
$('#btnPractice').onclick = practice;
$('#btnReview').onclick = loadReview;
$('#btnLessons').onclick = (e) => {
  e.stopPropagation();
  const m = $('#lessonMenu');
  m.classList.toggle('hidden');
  $('#btnLessons').setAttribute('aria-expanded', String(!m.classList.contains('hidden')));
};
$('#lessonMenu').onclick = (e) => {
  const b = e.target.closest('button[data-id]');
  if (!b) return;
  $('#lessonMenu').classList.add('hidden');
  send(`/api/lessons/${b.dataset.id}/start`, { index: 0 });
  switchTab('coach');
};
document.addEventListener('click', (e) => {
  if (!e.target.closest('.menu-wrap')) $('#lessonMenu').classList.add('hidden');
});
$$('.tab').forEach((t) => t.addEventListener('click', () => switchTab(t.dataset.tab)));

$('#banner').addEventListener('click', async (e) => {
  const act = e.target.closest('[data-act]')?.dataset.act;
  if (!act) return;
  if (act === 'takeback') await send('/api/retry', { action: 'takeback' });
  else if (act === 'playon') await send('/api/retry', { action: 'play_on' });
  else if (act === 'threat') { reveal.threat = true; renderBanner(); renderBoard(); }
  else if (act === 'answer') { reveal.answer = true; renderBanner(); renderBoard(); }
  else if (act === 'next') await send(`/api/lessons/${S.lesson.id}/start`, { index: S.lesson.index + 1 });
  else if (act === 'retry-lesson') await send('/api/lessons/retry');
  else if (act === 'lessons') { $('#lessonMenu').classList.remove('hidden'); e.stopPropagation(); }
  else if (act === 'practice') practice();
  else if (act === 'new') openNewGame();
  else if (act === 'review') { switchTab('review'); loadReview(); }
  else if (act === 'engine') await send('/api/engine_reply');
  else if (act === 'back') leaveView();
});

function openNewGame() {
  const dlg = $('#newGameDlg');
  const f = $('#newGameForm');
  f.color.value = settings.color;
  f.opponent.value = settings.opponent;
  $('#levelRange').value = settings.level;
  $('#levelName').textContent = levelName(settings.level);
  $('#optAutoQueen').checked = settings.autoQueen;
  $('#optEval').checked = settings.showEval;
  $('#optSound').checked = settings.sound;
  dlg.showModal();
}
$('#levelRange').oninput = (e) => { $('#levelName').textContent = levelName(Number(e.target.value)); };
$('#newGameDlg').addEventListener('close', () => {
  const dlg = $('#newGameDlg');
  const f = $('#newGameForm');
  settings.autoQueen = $('#optAutoQueen').checked;
  settings.showEval = $('#optEval').checked;
  settings.sound = $('#optSound').checked;
  if (dlg.returnValue === 'ok') {
    settings.color = f.color.value;
    settings.level = Number($('#levelRange').value);
    settings.opponent = f.opponent.value;
    saveSettings();
    startGame();
  } else {
    saveSettings();
    if (S) renderEval();
  }
});

document.addEventListener('keydown', (e) => {
  if (e.target.closest('input, textarea, dialog')) return;
  if (e.key === 'h') askHint();
  else if (e.key === 'f') $('#btnFlip').click();
  else if (e.key === 'n') openNewGame();
  else if (e.key === 'Escape' && viewing) leaveView();
});

// On phones the banner (lesson task, take-back prompt) sits right under the board, not below the fold.
const narrow = window.matchMedia('(max-width: 1020px)');
function placeBanner() {
  const b = $('#banner');
  if (narrow.matches) $('.board-col').insertBefore(b, $('.board-col').firstChild);
  else $('.panel').insertBefore(b, $('.tabs'));
}
narrow.addEventListener('change', placeBanner);
placeBanner();

window.__cc = { get state() { return S; }, cg };  // handy for debugging and GUI tests
loadLessons();
updateDue();
connect();

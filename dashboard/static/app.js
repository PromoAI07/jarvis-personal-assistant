/* J.A.R.V.I.S Command Deck, live HUD client.
   Neural network driven by anime.js v4; node pulses fire in sync with the
   actual voice amplitude streamed from the JARVIS core over WebSocket. */

import { animate, stagger, engine } from './anime.esm.min.js';

engine.fps = 30;   // HUD animations at 30 fps: smooth to the eye, half the GPU work

const $ = (id) => document.getElementById(id);
const SVG_NS = 'http://www.w3.org/2000/svg';

/* ── State ─────────────────────────────────────────────────────────── */
let jarvisState = 'OFFLINE';
let speechLevel = 0;          // 0..1, decays between WS frames
let lastLevelAt = 0;

/* ── Neural core: spectrum network wrapped around an arc reactor ───── */
const svg = $('neural-net');
const LAYERS = [4, 7, 9, 7, 4];
const HUES = ['#00e5ff', '#3d8bff', '#9b5cff', '#ff3dbe', '#ffb300'];   // one colour per layer
const W = 720, H = 520, CX = W / 2, CY = H / 2;
const nodes = [];   // {x, y, el, halo, hue}
const edges = [];   // {a, b, el}
const eqBars = [];  // {line, cos, sin, len}
const REDUCED = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
let micLevel = 0, lastMicAt = 0;
let coreGlow = null;

const STATE_COLOR = {
  LISTENING: '#00e5ff',
  THINKING: '#b46bff',
  PROCESSING: '#ffb300',
  SPEAKING: '#ff3dbe',
  MUTED: '#ff3b4e',
  OFFLINE: '#3a5566',
};

function svgEl(tag, attrs = {}, parent = svg) {
  const e = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
}

function buildDefs() {
  const defs = svgEl('defs');
  const grad = (id, stops, x2 = '1', y2 = '1', x1 = '0') => {
    const g = svgEl('linearGradient', { id, x1, y1: '0', x2, y2 }, defs);
    stops.forEach(([o, c]) => svgEl('stop', { offset: o, 'stop-color': c }, g));
  };
  grad('ring-cool', [['0%', '#00e5ff'], ['50%', '#9b5cff'], ['100%', '#ff3dbe']]);
  grad('ring-warm', [['0%', '#ffb300'], ['100%', '#ff3dbe']], '0', '1', '1');
  grad('ring-fresh', [['0%', '#3dffa8'], ['100%', '#3d8bff']]);
  const core = svgEl('radialGradient', { id: 'core-grad' }, defs);
  svgEl('stop', { offset: '0%', 'stop-color': '#ffffff', 'stop-opacity': '0.95' }, core);
  svgEl('stop', { offset: '30%', class: 'core-stop', 'stop-opacity': '0.65' }, core);
  svgEl('stop', { offset: '100%', class: 'core-stop', 'stop-opacity': '0' }, core);
  const glow = svgEl('filter', { id: 'glow', x: '-50%', y: '-50%', width: '200%', height: '200%' }, defs);
  svgEl('feGaussianBlur', { stdDeviation: '2.5', result: 'b' }, glow);
  const merge = svgEl('feMerge', {}, glow);
  svgEl('feMergeNode', { in: 'b' }, merge);
  svgEl('feMergeNode', { in: 'SourceGraphic' }, merge);
}

function buildReactor() {
  // Equalizer + core live on a small <canvas> in the middle (built below):
  // redrawing it is tiny, unlike re-drawing a full-size SVG every frame.
  buildCoreCanvas();

  // Rotating HUD rings. Each spinning set is its OWN <svg> layer turned by a
  // compositor animation: the GPU just rotates a finished picture instead of
  // redrawing every ring 60 times a second (that redraw maxed out the iGPU).
  const cw = ringLayer(), ccw = ringLayer(), ticks = ringLayer();
  const RINGS = [
    { L: cw,  r: 246, w: 1,   dash: '2 8',          s: 'url(#ring-cool)',  o: 0.55 },
    { L: ccw, r: 226, w: 4,   dash: '90 26 8 26',   s: 'url(#ring-warm)',  o: 0.30 },
    { L: cw,  r: 196, w: 1.2, dash: '170 50',       s: 'state',            o: 0.55 },
    { L: ccw, r: 160, w: 9,   dash: '3 9',          s: 'url(#ring-fresh)', o: 0.16 },
    { L: cw,  r: 128, w: 1.6, dash: '230 70 30 70', s: 'url(#ring-cool)',  o: 0.65 },
    { L: ccw, r: 104, w: 1,   dash: '1 5',          s: 'state',            o: 0.6 },
  ];
  for (const R of RINGS) {
    const c = svgEl('circle', {
      cx: CX, cy: CY, r: R.r, fill: 'none',
      'stroke-width': R.w, 'stroke-dasharray': R.dash, opacity: R.o,
    }, R.L);
    if (R.s === 'state') c.setAttribute('class', 'ring-state');
    else c.setAttribute('stroke', R.s);
  }
  spin(cw, 1, 90000);
  spin(ccw, -1, 60000);
  spin(ticks, -1, 200000);

  // Compass ticks (major every 30 degrees), turning very slowly.
  for (let i = 0; i < 72; i++) {
    const a = (i / 72) * Math.PI * 2, major = i % 6 === 0;
    const r1 = major ? 204 : 208, r2 = 214;
    svgEl('line', {
      x1: CX + Math.cos(a) * r1, y1: CY + Math.sin(a) * r1,
      x2: CX + Math.cos(a) * r2, y2: CY + Math.sin(a) * r2,
      class: 'hud-tick' + (major ? ' major' : ''),
    }, ticks);
  }
}

/* Core canvas: a square covering radius CORE_R (in network units) around the
   centre, sized to match however the SVG is scaled. */
const CORE_R = 120;
let coreCtx = null, coreCanvas = null, coreScale = 1, coreDpr = 1;

function buildCoreCanvas() {
  coreCanvas = document.createElement('canvas');
  coreCanvas.className = 'core-canvas';
  svg.parentNode.insertBefore(coreCanvas, svg);
  coreCtx = coreCanvas.getContext('2d');
  // Voice equalizer ring: 48 bars, colour sweeping cyan > violet > magenta > violet > cyan.
  for (let i = 0; i < 48; i++) {
    const a = (i / 48) * Math.PI * 2 - Math.PI / 2;
    const hue = 188 + 140 * (0.5 - 0.5 * Math.cos((i / 48) * Math.PI * 2));
    eqBars.push({ cos: Math.cos(a), sin: Math.sin(a), color: `hsl(${hue}, 100%, 62%)`, len: 4 });
  }
  const fit = () => {
    const r = svg.getBoundingClientRect();
    coreScale = Math.min(r.width / W, r.height / H) || 1;
    coreDpr = window.devicePixelRatio || 1;
    const css = 2 * CORE_R * coreScale;
    coreCanvas.style.width = coreCanvas.style.height = css + 'px';
    coreCanvas.width = coreCanvas.height = Math.max(1, Math.round(css * coreDpr));
    coreDirty = true;
  };
  fit();
  new ResizeObserver(fit).observe(svg);
}

function drawCore(live, glowR) {
  const c = coreCtx, k = coreScale * coreDpr;
  c.setTransform(1, 0, 0, 1, 0, 0);
  c.clearRect(0, 0, coreCanvas.width, coreCanvas.height);
  c.setTransform(k, 0, 0, k, CORE_R * k, CORE_R * k);   // origin = reactor centre, units = network units
  const col = STATE_COLOR[jarvisState] || STATE_COLOR.OFFLINE;
  // glow
  const g = c.createRadialGradient(0, 0, 0, 0, 0, glowR);
  g.addColorStop(0, 'rgba(255,255,255,0.95)');
  g.addColorStop(0.3, col + 'a6');
  g.addColorStop(1, col + '00');
  c.fillStyle = g;
  c.beginPath(); c.arc(0, 0, glowR, 0, Math.PI * 2); c.fill();
  // equalizer bars
  c.lineWidth = 3; c.lineCap = 'round';
  for (const b of eqBars) {
    c.strokeStyle = b.color;
    c.beginPath();
    c.moveTo(b.cos * 64, b.sin * 64);
    c.lineTo(b.cos * (66 + b.len), b.sin * (66 + b.len));
    c.stroke();
  }
  // state ring + white heart
  c.globalAlpha = 0.85; c.strokeStyle = col; c.lineWidth = 1.5;
  c.beginPath(); c.arc(0, 0, 46, 0, Math.PI * 2); c.stroke();
  c.globalAlpha = 0.25; c.fillStyle = '#fff';
  c.beginPath(); c.arc(0, 0, 15, 0, Math.PI * 2); c.fill();
  c.globalAlpha = 1;
  c.beginPath(); c.arc(0, 0, 9, 0, Math.PI * 2); c.fill();
}

/* A full-size transparent <svg> sitting under the network, for one spinning ring set. */
function ringLayer() {
  const s = document.createElementNS(SVG_NS, 'svg');
  s.setAttribute('viewBox', `0 0 ${W} ${H}`);
  s.setAttribute('preserveAspectRatio', 'xMidYMid meet');
  s.setAttribute('class', 'ring-layer');
  svg.parentNode.insertBefore(s, svg);
  return s;
}

/* Endless rotation on the compositor thread (no repaint, almost free on the GPU). */
function spin(layer, dir, duration) {
  if (REDUCED || !layer.animate) return;
  layer.animate(
    [{ transform: 'rotate(0deg)' }, { transform: `rotate(${dir * 360}deg)` }],
    { duration, iterations: Infinity, easing: 'linear' });
}

function buildNetwork() {
  const edgeGroup = ringLayer();   // ~170 lines that never change: drawn once, on their own layer
  // Halos sit on two layers that breathe out of phase by fading the whole
  // layer (a compositor fade, no redraw), instead of animating 28 circles.
  const haloLayers = [ringLayer(), ringLayer()];
  const nodeGroup = svgEl('g');   // no blur filter: re-blurring on every pulse cost the most GPU

  const layerX = LAYERS.map((_, i) => 90 + (i * (W - 180)) / (LAYERS.length - 1));
  const layers = [];

  LAYERS.forEach((count, li) => {
    const layer = [];
    for (let i = 0; i < count; i++) {
      const x = layerX[li] + (li % 2 ? 14 : -14) * Math.sin(i * 2.4);
      const y = H / 2 + (i - (count - 1) / 2) * (H - 120) / Math.max(count - 1, 1) * 0.82;
      if (Math.hypot(x - CX, y - CY) < 72) continue;   // leave the reactor heart clear
      const hue = HUES[li];
      const halo = svgEl('circle', { class: 'nn-node-halo', cx: x, cy: y, r: 13, fill: hue }, haloLayers[nodes.length % 2]);
      const core = svgEl('circle', { class: 'nn-node', cx: x, cy: y, r: 3.6, fill: hue }, nodeGroup);
      const node = { x, y, el: core, halo, hue };
      layer.push(node);
      nodes.push(node);
    }
    layers.push(layer);
  });

  for (let li = 0; li < layers.length - 1; li++) {
    for (const a of layers[li]) {
      for (const b of layers[li + 1]) {
        const line = svgEl('line', {
          class: 'nn-edge', stroke: a.hue,
          x1: a.x, y1: a.y, x2: b.x, y2: b.y,
        }, edgeGroup);
        edges.push({ a, b, el: line });
      }
    }
  }

  // Ambient breathing: the two halo layers fade in turn, forever.
  if (!REDUCED) haloLayers.forEach((L, i) => L.animate(
    [{ opacity: 1 }, { opacity: 0.35 }, { opacity: 1 }],
    { duration: 3200, iterations: Infinity, easing: 'ease-in-out', delay: -1600 * i }));
}

/* Fire one signal pulse along a random edge, coloured like where it lands. */
function firePulse(strength = 0.5) {
  if (!edges.length) return;
  const edge = edges[(Math.random() * edges.length) | 0];
  const forward = Math.random() > 0.25;
  const from = forward ? edge.a : edge.b;
  const to = forward ? edge.b : edge.a;
  const color = jarvisState === 'SPEAKING' && Math.random() < 0.4 ? STATE_COLOR.SPEAKING : to.hue;

  const dot = svgEl('circle', {
    class: 'nn-pulse', cx: from.x, cy: from.y,
    r: 1.8 + strength * 2.8, fill: color,
  });

  // The edge it travels lights up for a moment (a temporary copy on the live
  // layer, so the static edge layer is never redrawn).
  if (strength > 0.35 && Math.random() < 0.5) {   // only the stronger half of pulses leave a trail
    const trail = svgEl('line', {
      x1: from.x, y1: from.y, x2: to.x, y2: to.y,
      stroke: color, 'stroke-width': 1.2, opacity: 0.7,
    });
    animate(trail, {
      opacity: 0,
      duration: 500,
      ease: 'outQuad',
      onComplete: () => trail.remove(),
    });
  }
  animate(dot, {
    cx: to.x,
    cy: to.y,
    opacity: [{ to: 1, duration: 60 }, { to: 0.1, duration: 240, delay: 140 }],
    duration: 300 + Math.random() * 380 - strength * 120,
    ease: 'inOutQuad',
    onComplete: () => {
      dot.remove();
      animate(to.el, {
        r: [{ to: 6 + strength * 3.5 }, { to: 3.6 }],
        duration: 320,
        ease: 'outQuad',
      });
    },
  });
}

/* Spawner: pulse rate follows the live voice level. */
setInterval(() => {
  if (document.hidden) return;   // minimised: don't queue up animations nobody sees
  const now = Date.now();
  if (now - lastLevelAt > 300) speechLevel *= 0.6;   // JARVIS stopped talking
  if (now - lastMicAt > 300) micLevel *= 0.6;

  if (jarvisState === 'SPEAKING') {
    const count = Math.round(0.6 + speechLevel * (REDUCED ? 1 : 2.4));   // 1 to 3 per tick: lively, light on the GPU
    for (let i = 0; i < count; i++) setTimeout(() => firePulse(speechLevel), i * 12);
  } else if (jarvisState === 'THINKING' || jarvisState === 'PROCESSING') {
    if (Math.random() < 0.75) firePulse(0.45);
  } else if (jarvisState === 'LISTENING') {
    if (Math.random() < 0.22 + micLevel * 0.5) firePulse(0.25 + micLevel * 0.4);
  }
}, 110);

/* Reactor frame loop. Redraw rate follows what is happening:
   30 fps while there is sound or thinking, 10 fps for the quiet idle
   breathing, and nothing at all once offline/muted has settled. */
let lastFrame = 0, coreDirty = true, lastState = '';
function reactorFrame(t) {
  requestAnimationFrame(reactorFrame);
  const asleep = jarvisState === 'OFFLINE' || jarvisState === 'MUTED';
  const busy = jarvisState === 'THINKING' || jarvisState === 'PROCESSING';
  const live = asleep ? 0 : Math.max(speechLevel, micLevel * 0.85);
  if (jarvisState !== lastState) { lastState = jarvisState; coreDirty = true; }
  const active = busy || live > 0.03;
  if (t - lastFrame < (active ? 33 : 100)) return;
  lastFrame = t;
  const s = t / 1000;
  let moving = false;
  for (let i = 0; i < eqBars.length; i++) {
    const b = eqBars[i];
    const idle = asleep ? 1.5 : 2.5 + 2 * Math.sin(s * 1.6 + i * 0.45);
    const wave = 0.55 + 0.45 * Math.sin(s * 9 + i * 1.7) * Math.sin(s * 4.3 + i * 0.6);
    const spin = busy ? 6 + 14 * Math.max(0, Math.sin(s * 5 - i * 0.4)) : 0;
    const target = Math.max(idle, live * 46 * wave, spin);
    const step = (target - b.len) * (active ? 0.3 : 0.6);
    if (Math.abs(step) > 0.05) moving = true;
    b.len += step;
  }
  if (asleep && !moving && !coreDirty) return;   // nothing changed: skip the redraw entirely
  coreDirty = false;
  const breathe = asleep ? 0 : 3 * Math.sin(s * 2);
  drawCore(live, 54 + breathe + live * 30);
}

/* ── State / activity / transcript ─────────────────────────────────── */
const stateBadge = $('state-badge');
const coreLabel = $('core-state-label');

function setState(s) {
  jarvisState = (s || 'OFFLINE').toUpperCase();
  stateBadge.textContent = jarvisState;
  stateBadge.className = 'state-badge state-' + jarvisState.toLowerCase();
  coreLabel.textContent = jarvisState;
  document.body.dataset.state = jarvisState.toLowerCase();
  animate(stateBadge, { scale: [{ to: 1.12 }, { to: 1 }], duration: 350, ease: 'outBack' });
}

function addTranscript(line) {
  const box = $('transcript');
  if (box.firstElementChild && box.firstElementChild.classList.contains('dim')) box.innerHTML = '';
  const div = document.createElement('div');
  let cls = 'sys';
  if (/^you:/i.test(line)) cls = 'you';
  else if (/^jarvis:/i.test(line)) cls = 'jarvis';
  else if (/^err/i.test(line)) cls = 'err';
  else if (/^night/i.test(line)) cls = 'night';
  div.className = cls;
  div.textContent = line;
  box.appendChild(div);
  while (box.children.length > 120) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}

/* Raw behind-the-scenes feed (prints, tool calls, Gemini errors, tracebacks) */
function addConsole(line) {
  const box = $('console-feed');
  if (!box) return;
  if (box.firstElementChild && box.firstElementChild.classList.contains('dim')) box.innerHTML = '';
  const div = document.createElement('div');
  if (/(traceback|error|exception|❌|⚠|failed|1007|1011|quota|resource_exhausted|timed out|denied|forbidden|unsafe)/i.test(line))
    div.className = 'c-err';
  else if (/(warn|reconnect|rate ?limit|fallback|retry|cancelled)/i.test(line))
    div.className = 'c-warn';
  else if (/(✅|connected|ready|saved|opened|launched|done\b)/i.test(line))
    div.className = 'c-ok';
  div.textContent = line;
  box.appendChild(div);
  while (box.children.length > 300) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}

/* ── Panels ────────────────────────────────────────────────────────── */
function renderMetrics(m) {
  const set = (key, val) => {
    const bar = $('bar-' + key), label = $('val-' + key);
    if (!bar) return;
    bar.style.width = val + '%';
    bar.classList.toggle('warn', val > 85);
    label.textContent = Math.round(val) + '%';
  };
  set('cpu', m.cpu); set('ram', m.ram); set('disk', m.disk);
  if (m.gpu >= 0) set('gpu', m.gpu);
  else { $('val-gpu').textContent = '--%'; $('bar-gpu').style.width = '0%'; }
  $('metrics-sub').textContent =
    `RAM ${m.ram_used_gb}/${m.ram_total_gb} GB · uptime ${m.uptime_h}h`;
}

function renderEmails(emails, configured, error) {
  const ul = $('email-list');
  const status = $('email-status');
  ul.innerHTML = '';
  if (!configured) {
    status.textContent = 'NOT CONFIGURED';
    ul.innerHTML = '<li class="dim">Add gmail_address + gmail_app_password to config/api_keys.json</li>';
    return;
  }
  status.textContent = error ? 'ERROR' : (emails.length + ' MESSAGES');
  if (error) {
    const li = document.createElement('li');
    li.className = 'dim';
    li.textContent = error;
    ul.appendChild(li);
    return;
  }
  if (!emails.length) { ul.innerHTML = '<li class="dim">Inbox is quiet.</li>'; return; }
  for (const m of emails) {
    const li = document.createElement('li');
    li.innerHTML = `<b></b><small></small>`;
    li.querySelector('b').textContent = `${m.from_name} — ${m.subject}`;
    li.querySelector('small').textContent = `${m.date} · ${m.snippet.slice(0, 90)}`;
    ul.appendChild(li);
  }
}

function renderVault(v) {
  const projects = $('project-list');
  projects.innerHTML = '';
  if (!v.ok) {
    const li = document.createElement('li');
    li.className = 'dim';
    li.textContent = v.error;
    projects.appendChild(li);
    return;
  }
  for (const p of v.projects) {
    const li = document.createElement('li');
    li.innerHTML = `<b></b><small></small>`;
    li.querySelector('b').textContent = p.name;
    li.querySelector('small').textContent = `${p.notes} notes · last touched ${p.last_touched}`;
    projects.appendChild(li);
  }
  const recent = $('vault-recent');
  recent.innerHTML = '';
  for (const n of v.recent) {
    const li = document.createElement('li');
    li.innerHTML = `<b></b><small></small>`;
    li.querySelector('b').textContent = n.name;
    li.querySelector('small').textContent = `${n.path} · ${n.modified}`;
    recent.appendChild(li);
  }
  const tasks = $('vault-tasks');
  tasks.innerHTML = v.tasks.length ? '' : '<li class="dim">No open tasks found.</li>';
  for (const t of v.tasks) {
    const li = document.createElement('li');
    li.innerHTML = `☐ <span></span><small></small>`;
    li.querySelector('span').textContent = t.task;
    li.querySelector('small').textContent = t.note;
    tasks.appendChild(li);
  }
}

function renderNight(n) {
  $('night-meta').textContent =
    (n.running ? '● RUNNING NOW — ' : '') +
    `armed ${n.enabled ? 'ON' : 'OFF'} · fires ${String(n.hour).padStart(2, '0')}:${String(n.minute).padStart(2, '0')}` +
    (n.last_run ? ` · last ${n.last_run}` : '');
  const ul = $('night-tasks');
  ul.innerHTML = n.tasks.length ? '' : '<li class="dim">Queue empty — say "tonight, …" to JARVIS.</li>';
  n.tasks.forEach((t, i) => {
    const li = document.createElement('li');
    li.textContent = `${i + 1}. ${t.goal}`;
    const small = document.createElement('small');
    small.textContent = `runner: ${t.runner}`;
    li.appendChild(small);
    ul.appendChild(li);
  });
}

/* ── Gemini free-tier meter ────────────────────────────────────────── */
let gemUsage = null;

function fmtNum(n) {
  n = Number(n) || 0;
  if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 1 : 2) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e4 ? 0 : 1) + 'k';
  return String(Math.round(n));
}

function fmtDuration(sec) {
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h ? `${h}h ${m}m` : `${m}m`;
}

const LIMIT_WORDS = {
  rpd: 'requests per day', rpm: 'requests per minute',
  tpm: 'input tokens per minute', tpd: 'tokens per day', sessions: 'live sessions',
};

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function renderGemReset() {
  const span = $('gem-reset');
  if (!span || !gemUsage || !gemUsage.reset_at) return;
  span.textContent = 'resets in ' + fmtDuration(gemUsage.reset_at - Date.now() / 1000);
  span.title = 'Daily quotas reset at midnight Pacific time';
}

function renderUsage(u) {
  if (!u || !Array.isArray(u.models)) return;
  gemUsage = u;
  if (u.links && u.links.usage) $('gem-studio').href = u.links.usage;

  // Today's totals
  const t = u.totals || {};
  const today = $('gem-today');
  today.innerHTML = '';
  const line1 = el('div', 'gem-line');
  const main = el('span');
  main.append(el('b', '', fmtNum(t.requests)), ' requests  ', el('b', '', fmtNum(t.tokens)), ' tokens today');
  const reset = el('span');
  reset.id = 'gem-reset';
  line1.append(main, reset);
  const line2 = el('div', 'gem-line2', `in ${fmtNum(t.in)} / out ${fmtNum(t.out)} tokens`);
  if (t.blocked) line2.append('  ·  ', el('span', 'bad', `${t.blocked} refused by Google`));
  today.append(line1, line2);
  renderGemReset();

  // 7-day token bars
  const week = $('gem-week');
  week.innerHTML = '';
  const peak = Math.max(1, ...(u.week || []).map(d => d.tokens || 0));
  (u.week || []).forEach((d, i, arr) => {
    const bar = el('div', i === arr.length - 1 ? 'today' : '');
    bar.style.height = Math.max(8, Math.round(100 * (d.tokens || 0) / peak)) + '%';
    bar.title = `${d.day}: ${fmtNum(d.requests)} requests, ${fmtNum(d.tokens)} tokens`;
    week.appendChild(bar);
  });

  // One row per model
  const box = $('gem-models');
  box.innerHTML = '';
  for (const m of u.models) {
    const lim = m.limits || {};
    const row = el('div', 'gem-row');
    const head = el('div', 'gem-head');
    const name = el('span');
    name.appendChild(el('b', '', m.label));
    if (m.live) name.appendChild(el('span', 'gem-tag', 'VOICE'));
    name.title = m.model;
    head.appendChild(name);

    const num = el('span', 'gem-num');
    let pct = null, limitSrc = '';
    if (m.live) {
      num.textContent = fmtNum(m.tokens) + ' tokens';
      if (lim.tpm) { pct = 100 * m.minute_tokens / lim.tpm.value; limitSrc = lim.tpm.source; }
    } else if (lim.rpd) {
      num.append(fmtNum(m.requests) + ' / ' + fmtNum(lim.rpd.value), el('i', '', ' today'));
      pct = 100 * m.requests / lim.rpd.value; limitSrc = lim.rpd.source;
    } else {
      num.append(fmtNum(m.requests), el('i', '', ' today, limit ?'));
      if (lim.rpm) { pct = 100 * m.minute_requests / lim.rpm.value; limitSrc = lim.rpm.source; }
    }
    head.appendChild(num);
    row.appendChild(head);

    if (pct !== null) {
      const bar = el('div', 'bar');
      const fill = el('div');
      fill.style.width = Math.min(100, pct).toFixed(1) + '%';
      fill.classList.toggle('warn', pct > 85);
      bar.appendChild(fill);
      bar.title = limitSrc === 'google' ? 'Limit learned from Google' : 'Limit from config/gemini_limits.json';
      row.appendChild(bar);
    }

    const sub = el('div', 'gem-sub');
    const bits = [];
    if (m.live) {
      bits.push(`${fmtNum(m.requests)} turns`, `${m.sessions} session${m.sessions === 1 ? '' : 's'}`);
      bits.push(lim.tpm ? `now ${fmtNum(m.minute_tokens)} / ${fmtNum(lim.tpm.value)} tok/min`
                        : `now ${fmtNum(m.minute_tokens)} tok/min`);
    } else {
      bits.push(`in ${fmtNum(m.in)} / out ${fmtNum(m.out)} tokens`);
      if (lim.rpm) bits.push(`now ${m.minute_requests} / ${lim.rpm.value} per min`);
      else if (m.minute_requests) bits.push(`now ${m.minute_requests} per min`);
    }
    sub.textContent = bits.join('  ·  ');
    if (m.blocked) sub.append('  ·  ', el('span', 'warn', `${m.blocked} refused by Google`));
    if (m.local) sub.append('  ·  ', el('span', 'ok', `${m.local} answered locally`));
    row.appendChild(sub);
    box.appendChild(row);
  }

  // Last time Google said "quota exceeded" (only if it was in the last 24h)
  const blk = $('gem-block');
  const b = u.last_block;
  if (b && b.at && (Date.now() / 1000 - b.at) < 86400) {
    const when = new Date(b.at * 1000).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
    const what = b.kind ? `${fmtNum(b.value)} ${LIMIT_WORDS[b.kind] || b.kind} used up` : 'quota exceeded';
    const row = u.models.find(x => x.model === b.model);
    const name = row ? row.label : String(b.model || 'Gemini').replace(/^gemini-/, '');
    let msg = `Google refused ${name} at ${when}: ${what}.`;
    if (b.retry_s) msg += ` Retry after ${Math.ceil(b.retry_s)}s.`;
    blk.textContent = msg;
    blk.hidden = false;
  } else {
    blk.hidden = true;
  }

  const unknown = u.models.some(m => !(m.limits || {}).rpd && !m.live);
  $('gem-note').textContent =
    `JARVIS's own count since ${u.since}. ` +
    (unknown ? 'Limits marked ? are learned the first time Google refuses a call, or set them in config/gemini_limits.json. '
             : '') +
    'Exact figures: AI Studio.';
}

function setCamera(on) {
  const panel = $('camera-panel');
  const img = $('camera-img');
  if (on) {
    img.src = '/api/camera/stream?t=' + Date.now();   // cache-bust restarts the stream
    panel.hidden = false;
  } else {
    panel.hidden = true;
    img.src = '';
  }
}

function setCameraSize(size) {
  const full = size !== 'small';
  $('camera-panel').classList.toggle('full', full);
  $('camera-size-btn').textContent = full ? 'SMALL' : 'FULL';
}
$('camera-size-btn').addEventListener('click', () => {
  setCameraSize($('camera-panel').classList.contains('full') ? 'small' : 'full');
});

function renderActivity(text) {
  $('activity-banner').textContent = text || '';
  const ul = $('agent-tasks');
  ul.innerHTML = text
    ? `<li>▶ ${text}</li>`
    : '<li class="dim">No agent tasks running.</li>';
}

/* ── REST bootstrap + periodic refresh ─────────────────────────────── */
async function refreshREST() {
  try {
    const v = await (await fetch('/api/vault')).json();
    renderVault(v);
  } catch {}
  try {
    const e = await (await fetch('/api/emails')).json();
    renderEmails(e.emails, e.configured, e.error);
  } catch {}
  try {
    const n = await (await fetch('/api/nightshift')).json();
    renderNight(n);
  } catch {}
  try {
    renderUsage(await (await fetch('/api/usage')).json());
  } catch {}
}

/* ── WebSocket link to the JARVIS core ─────────────────────────────── */
function connectWS() {
  const ws = new WebSocket(`ws://${location.host}/ws`);
  ws.onopen = () => $('ws-dot').classList.add('on');
  ws.onclose = () => {
    $('ws-dot').classList.remove('on');
    setState('OFFLINE');
    setTimeout(connectWS, 2000);
  };
  ws.onmessage = (ev) => {
    const { type, data } = JSON.parse(ev.data);
    switch (type) {
      case 'init':
        setState(data.state);
        renderActivity(data.activity);
        setCameraSize(data.camera_size || 'full');
        setCamera(!!data.camera);
        renderMute(!!data.muted);
        renderFile(data.file || '');
        data.logs.forEach(l => addTranscript(l.line));
        if (data.console) data.console.forEach(l => addConsole(l.line));
        if (data.usage) renderUsage(data.usage);
        break;
      case 'usage': renderUsage(data); break;
      case 'state': setState(data); break;
      case 'level':
        speechLevel = Math.min(1, data);
        lastLevelAt = Date.now();
        break;
      case 'miclevel': {
        micLevel = Math.min(1, data);
        lastMicAt = Date.now();
        const pct = Math.min(100, Math.round(data * 100));
        $('mic-fill').style.width = pct + '%';
        clearTimeout(window._micDecay);
        window._micDecay = setTimeout(() => { $('mic-fill').style.width = '0%'; }, 400);
        break;
      }
      case 'camera': setCamera(data); break;
      case 'camerasize': setCameraSize(data); break;
      case 'mutestate': renderMute(!!data); break;
      case 'file': renderFile(data || ''); break;
      case 'shutdown':
        addTranscript('SYS: JARVIS shutting down. Goodbye, sir.');
        setState('OFFLINE');
        setTimeout(() => window.close(), 250);   // app windows may close themselves
        break;
      case 'activity': renderActivity(data); break;
      case 'log': addTranscript(data); break;
      case 'console': addConsole(data); break;
      case 'metrics': renderMetrics(data); break;
      case 'emails': renderEmails(data, true, ''); break;
      case 'night': renderNight(data); break;
    }
  };
}

/* ── Command box ───────────────────────────────────────────────────── */
$('cmd-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const input = $('cmd-input');
  const text = input.value.trim();
  if (!text) return;
  input.value = '';
  addTranscript('You: ' + text);
  try {
    const r = await (await fetch('/api/command', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text }),
    })).json();
    if (!r.ok) addTranscript('SYS: ' + (r.error || 'command failed'));
  } catch {
    addTranscript('SYS: dashboard server unreachable.');
  }
});

/* ── Mute button ───────────────────────────────────────────────────── */
let micMuted = false;

function renderMute(on) {
  micMuted = on;
  const b = $('mute-btn');
  b.textContent = on ? 'MUTED' : 'MIC ON';
  b.classList.toggle('muted', on);
}

$('mute-btn').addEventListener('click', async () => {
  try {
    await fetch('/api/mute', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ on: !micMuted }),
    });
  } catch {
    addTranscript('SYS: mute failed — JARVIS unreachable.');
  }
});

/* ── Microphone picker ─────────────────────────────────────────────── */
async function loadMics() {
  try {
    const r = await (await fetch('/api/mics')).json();
    const sel = $('mic-select');
    sel.innerHTML = '';
    for (const m of r.mics || []) {
      const o = document.createElement('option');
      o.value = m.name;
      o.textContent = m.name;
      if (r.current && m.name.toLowerCase().includes(r.current.toLowerCase())) o.selected = true;
      sel.appendChild(o);
    }
  } catch {}
}

$('mic-select').addEventListener('change', async (e) => {
  try {
    await fetch('/api/mic', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: e.target.value }),
    });
  } catch {
    addTranscript('SYS: mic switch failed.');
  }
});

/* ── File drop zone ────────────────────────────────────────────────── */
function renderFile(name) {
  $('file-chip').hidden = !name;
  $('drop-hint').hidden = !!name;
  $('file-name').textContent = name || '';
}

const dz = $('drop-zone');
['dragover', 'dragenter'].forEach(ev =>
  dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.add('drag'); }));
['dragleave', 'drop'].forEach(ev =>
  dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.remove('drag'); }));
dz.addEventListener('drop', async (e) => {
  const f = e.dataTransfer.files && e.dataTransfer.files[0];
  if (!f) return;
  addTranscript('SYS: uploading ' + f.name + '…');
  try {
    await fetch('/api/upload?name=' + encodeURIComponent(f.name), { method: 'POST', body: f });
  } catch {
    addTranscript('SYS: upload failed.');
  }
});
$('file-clear').addEventListener('click', async () => {
  try { await fetch('/api/upload/clear', { method: 'POST' }); } catch {}
});

/* ── Console: clear button ─────────────────────────────────────────── */
const _ccBtn = $('console-clear');
if (_ccBtn) _ccBtn.addEventListener('click', () => {
  const box = $('console-feed');
  if (box) box.innerHTML = '<div class="dim">Cleared.</div>';
});
// Don't let a missed drop navigate the whole page away from the deck.
window.addEventListener('dragover', e => e.preventDefault());
window.addEventListener('drop', e => e.preventDefault());

/* ── Power button — kills the (invisible) JARVIS process ───────────── */
$('power-btn').addEventListener('click', async () => {
  if (!window.confirm('Shut down JARVIS completely?')) return;
  try {
    await fetch('/api/shutdown', { method: 'POST' });
    addTranscript('SYS: shutdown signal sent. Goodbye, sir.');
    setState('OFFLINE');
  } catch {
    addTranscript('SYS: JARVIS is not reachable (already stopped?).');
  }
});

/* ── Clock ─────────────────────────────────────────────────────────── */
setInterval(() => {
  $('clock').textContent = new Date().toLocaleTimeString('en-GB', {
    hour: '2-digit', minute: '2-digit', second: '2-digit',
  });
  renderGemReset();
}, 1000);

/* ── Boot ──────────────────────────────────────────────────────────── */
buildDefs();
buildReactor();
buildNetwork();
requestAnimationFrame(reactorFrame);
setState('OFFLINE');
refreshREST();
loadMics();
setInterval(refreshREST, 5 * 60 * 1000);
connectWS();

/* ── AI brains: choose / test / swap LLM providers ─────────────────── */
const brEsc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
let brSnap = null;

async function brFetch(url, body) {
  const opt = body === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  };
  const r = await fetch(url, opt);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

function brChip(s) {
  const chip = $('brain-chip');
  if (!chip || !s) return;
  const labels = Object.fromEntries(s.providers.map(p => [p.name, p.label]));
  if (s.last && s.last.label && Date.now() / 1000 - s.last.at < 900) {
    chip.textContent = `${s.last.label.toUpperCase()} ${s.last.secs}s`;
  } else if (s.mode === 'single') {
    chip.textContent = (labels[s.single] || s.single).toUpperCase();
  } else {
    chip.textContent = { auto: 'AUTO', best: 'BEST', fastest: 'FASTEST' }[s.mode] || 'AUTO';
  }
  const ready = s.order_smart.length;
  $('brain-btn').title = `AI brains: ${ready} ready. Click to choose which LLMs JARVIS thinks with.`;
}

const brModels = {};          // provider -> models its key can use
const brManual = new Set();   // "provider|field" the Architect wants to type by hand

function brModelRow(p, field, label, title) {
  const value = p[field] || '';
  const gone = new Set(p.missing || []);
  const list = brModels[p.name];
  const manual = brManual.has(p.name + '|' + field);
  const attrs = `data-field="${field}" data-name="${p.name}" title="${title}" aria-label="${brEsc(p.label)}: ${title}"`;
  if (list && list.length && !manual) {
    let opts = field === 'vision' ? `<option value=""${value ? '' : ' selected'}>none (no pictures)</option>` : '';
    if (value && !list.includes(value)) opts += `<option value="${brEsc(value)}" selected>${brEsc(value)} (NOT AVAILABLE)</option>`;
    opts += list.map(m => `<option value="${brEsc(m)}"${m === value ? ' selected' : ''}>${brEsc(m)}${gone.has(m) ? ' (not found)' : ''}</option>`).join('');
    return `<div class="br-row"><small>${label}</small><select ${attrs}>${opts}</select>
      <button class="br-btn ghost" data-manual="${p.name}|${field}" title="Type a model name instead">✎</button></div>`;
  }
  const warn = gone.has(value) ? ' style="border-color: var(--red)"' : '';
  return `<div class="br-row"><small>${label}</small><input type="text" ${attrs} value="${brEsc(value)}"${warn}
    placeholder="${field === 'vision' ? 'empty = no pictures' : 'model name'}"></div>`;
}

async function brLoadModels(force) {
  if (!brSnap) return;
  const want = brSnap.providers.filter(p => p.enabled && p.has_key && (force || !brModels[p.name]));
  await Promise.all(want.map(async p => {
    try { brModels[p.name] = (await brFetch('/api/brains/models?name=' + encodeURIComponent(p.name))).models; } catch {}
  }));
  const typing = document.activeElement && document.activeElement.closest && document.activeElement.closest('#br-grid input');
  if (want.length && !typing && $('brains-dlg').open) brRender(brSnap);
}

function brState(p) {
  if (!p.enabled) return ['', 'off'];
  if (!p.has_key) return ['', p.custom ? 'needs address, model and key' : 'needs a key'];
  if (p.ready && p.missing && p.missing.length) return ['rest', 'ready, but not found: ' + p.missing.join(', ')];
  if (p.ready) return ['ready', 'ready'];
  if (/bad key|not found|signed out/.test(p.state)) return ['bad', p.state];
  return ['rest', p.state];
}

function brRender(s) {
  brSnap = s;
  brChip(s);
  document.querySelectorAll('.br-mode').forEach(b => b.classList.toggle('on', b.dataset.mode === s.mode));
  const sel = $('br-single');
  sel.innerHTML = s.providers.map(p => `<option value="${p.name}"${p.name === s.single ? ' selected' : ''}>${brEsc(p.label)}</option>`).join('');
  $('br-single-row').hidden = s.mode !== 'single';
  $('br-backup').checked = !!s.backup;
  $('br-paid').value = s.paid;

  const labels = Object.fromEntries(s.providers.map(p => [p.name, p.label]));
  const fmt = (o) => o.length ? o.map((n, i) => i === 0 ? `<b>${brEsc(labels[n])}</b>` : brEsc(labels[n])).join(' → ') : '<span class="no">none ready</span>';
  let last = '';
  if (s.last && s.last.label) last = `<br>Last answer: <b>${brEsc(s.last.label)}</b> (${brEsc(s.last.model)}) in ${s.last.secs}s.`;
  $('br-order').innerHTML = `Next big thinking job: ${fmt(s.order_smart)}<br>Next quick job: ${fmt(s.order_fast)}${last}`;

  const grid = $('br-grid');
  const open = new Set([...grid.querySelectorAll('details[open]')].map(d => d.dataset.name));
  grid.innerHTML = s.providers.map(p => {
    const [cls, state] = brState(p);
    const tag = p.local ? '<span class="br-tag local">LOCAL</span>' : p.free ? '<span class="br-tag free">FREE</span>' : '<span class="br-tag paid">PAID</span>';
    const lat = [p.lat_fast != null ? `quick ${p.lat_fast.toFixed(1)}s` : '', p.lat_smart != null ? `big ${p.lat_smart.toFixed(1)}s` : ''].filter(Boolean).join(', ');
    const stats = `today <b>${p.today_ok}</b> answers${p.today_fail ? `, ${p.today_fail} failed` : ''}${lat ? ` · speed ${lat}` : ''}`;
    let keyRow = '';
    if (p.key_fixed) {
      keyRow = `<div class="br-note">Key: the Gemini key in config/api_keys.json ${p.key_hint ? `(${brEsc(p.key_hint)})` : '(missing)'}</div>`;
    } else if (!p.keyless) {
      keyRow = `<div class="br-row">
        <input type="password" autocomplete="off" spellcheck="false" data-key="${p.name}" aria-label="${brEsc(p.label)} API key"
          placeholder="${p.key_hint ? 'saved ' + brEsc(p.key_hint) + ' (paste to replace)' : 'paste API key'}">
        <button class="br-btn" data-save="${p.name}">SAVE</button>
        ${p.key_hint ? `<button class="br-btn ghost" data-forget="${p.name}" title="Remove this key">✕</button>` : ''}
      </div>`;
    }
    const custom = p.custom ? `<div class="br-row"><small>URL</small><input type="text" data-field="base_url" data-name="${p.name}" value="${brEsc(p.base_url)}" placeholder="https://.../v1"></div>
      <div class="br-row"><small>NAME</small><input type="text" data-field="label" data-name="${p.name}" value="${brEsc(p.label)}"></div>` : '';
    return `<div class="br-card ${cls}">
      <div class="br-top">
        <span class="br-name" title="${brEsc(p.label)}">${brEsc(p.label)}</span>${tag}
        <label class="br-switch" title="Let JARVIS use this brain"><input type="checkbox" data-enable="${p.name}"${p.enabled ? ' checked' : ''} aria-label="Use ${brEsc(p.label)}"><span></span></label>
      </div>
      <div class="br-state"><span class="dot"></span>${brEsc(state)}</div>
      <div class="br-note">${brEsc(p.note)}${p.signup ? ` <a href="${brEsc(p.signup)}" target="_blank" rel="noopener">get a key ↗</a>` : ''}</div>
      ${keyRow}
      <details class="br-models" data-name="${p.name}"${open.has(p.name) || p.enabled ? ' open' : ''}>
        <summary>models: ${brEsc(p.fast || '?')} / ${brEsc(p.smart || '?')}</summary>
        ${custom}
        ${brModelRow(p, 'fast', 'QUICK', 'Model for quick jobs')}
        ${brModelRow(p, 'smart', 'BIG', 'Model for big thinking jobs')}
        ${p.vision !== null ? brModelRow(p, 'vision', 'PICS', 'Model that can look at pictures (none = no pictures)') : ''}
        ${brModels[p.name] ? `<div class="br-note">${brModels[p.name].length} models available with this key</div>` : (p.has_key && p.enabled ? '<div class="br-note">loading the model list…</div>' : '')}
      </details>
      <div class="br-row"><button class="br-btn" data-test="${p.name}">TEST</button><span class="br-stats">${stats}</span></div>
      <div class="br-result" id="br-res-${p.name}">${p.last_error && !p.ready && p.enabled ? '<span class="no">' + brEsc(p.last_error.slice(0, 160)) + '</span>' : ''}</div>
    </div>`;
  }).join('');
}

async function brSave(body) {
  try { brRender(await brFetch('/api/brains', body)); brLoadModels(false); }
  catch { addTranscript('SYS: could not save AI brain settings.'); }
}

async function brOpen() {
  try { brRender(await brFetch('/api/brains')); } catch { addTranscript('SYS: AI brains unavailable (JARVIS not running?).'); return; }
  $('brains-dlg').showModal();
  brLoadModels(true);
}

$('brain-btn').addEventListener('click', brOpen);
$('brains-close').addEventListener('click', () => $('brains-dlg').close());
document.querySelectorAll('.br-mode').forEach(b => b.addEventListener('click', () => brSave({ mode: b.dataset.mode })));
$('br-single').addEventListener('change', e => brSave({ single: e.target.value }));
$('br-backup').addEventListener('change', e => brSave({ backup: e.target.checked }));
$('br-paid').addEventListener('change', e => brSave({ paid: e.target.value }));

$('br-grid').addEventListener('change', e => {
  const t = e.target;
  if (t.dataset.enable) brSave({ providers: { [t.dataset.enable]: { enabled: t.checked } } });
  if (t.dataset.field) brSave({ providers: { [t.dataset.name]: { [t.dataset.field]: t.value } } });
});

$('br-grid').addEventListener('keydown', e => {
  if (e.key === 'Enter' && e.target.dataset.key) { e.preventDefault(); $('br-grid').querySelector(`[data-save="${e.target.dataset.key}"]`).click(); }
});

$('br-grid').addEventListener('click', async e => {
  const t = e.target.closest('button');
  if (!t) return;
  if (t.dataset.manual) {
    brManual.add(t.dataset.manual);
    brRender(brSnap);
    const [n, f] = t.dataset.manual.split('|');
    $('br-grid').querySelector(`input[data-name="${n}"][data-field="${f}"]`)?.focus();
    return;
  }
  if (t.dataset.save) {
    const name = t.dataset.save;
    const v = $('br-grid').querySelector(`[data-key="${name}"]`).value.trim();
    if (!v) return;
    await brSave({ providers: { [name]: { key: v, enabled: true } } });
    $('br-grid').querySelector(`[data-test="${name}"]`)?.click();     // check it straight away
  }
  if (t.dataset.forget) {
    if (!window.confirm('Remove the saved key for this brain?')) return;
    brSave({ providers: { [t.dataset.forget]: { key: '-' } } });
  }
  if (t.dataset.test) {
    const name = t.dataset.test;
    t.disabled = true; t.textContent = 'TESTING…';
    try {
      const r = await brFetch('/api/brains/test', { name });
      brRender(r.snapshot);
      const box = $('br-res-' + name);
      if (r.error) { box.innerHTML = `<span class="no">${brEsc(r.error)}</span>`; return; }
      box.innerHTML = Object.entries(r.results).map(([tier, x]) => {
        const nm = { fast: 'quick', smart: 'big', vision: 'pictures' }[tier] || tier;
        return x.ok ? `<span class="ok">✓ ${nm} ${brEsc(x.model)} ${x.secs}s</span>`
                    : `<span class="no">✕ ${nm} ${brEsc(x.model)}: ${brEsc(x.error)}${x.kind === 'model' ? ' (pick another in the list above)' : ''}</span>`;
      }).join('<br>');
    } catch { $('br-res-' + name).innerHTML = '<span class="no">test failed (JARVIS unreachable)</span>'; }
    finally { const b = $('br-grid').querySelector(`[data-test="${name}"]`); if (b) { b.disabled = false; b.textContent = 'TEST'; } }
  }
});

async function brPoll() {
  if ($('brains-dlg').open) return;          // don't redraw while the Architect is typing
  try { brChip(await brFetch('/api/brains')); } catch {}
}
brPoll();
setInterval(brPoll, 15000);
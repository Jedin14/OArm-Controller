// OArm Teleop — client.
import { RobotViewer } from './viewer.js';

// Plain ES modules, no build step. Motion uses critically damped springs that
// start from the on-screen value, so every transition can be interrupted.

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)');
const clamp = (v, a, b) => Math.min(b, Math.max(a, v));

function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k === 'html') el.innerHTML = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'dataset') Object.assign(el.dataset, v);
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : document.createTextNode(kid));
  return el;
}
const icon = (name) => {
  const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const u = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  u.setAttribute('href', `#i-${name}`);
  s.append(u);
  return s;
};

// ---------------------------------------------------------------------------
// Springs (Apple's response/damping parameterisation, mass = 1)
// ---------------------------------------------------------------------------
function spring({ from, to, velocity = 0, response = 0.35, damping = 1, onUpdate, onComplete }) {
  if (reduceMotion.matches) {
    onUpdate(to);
    onComplete?.();
    return { stop() {}, get value() { return to; }, get velocity() { return 0; } };
  }
  const k = (2 * Math.PI / response) ** 2;
  const c = 4 * Math.PI * damping / response;
  let x = from, v = velocity, last = performance.now(), raf = 0, done = false;
  const step = (now) => {
    const dt = Math.min(0.064, (now - last) / 1000);
    last = now;
    const n = Math.max(1, Math.ceil(dt / 0.004));
    const hh = dt / n;
    for (let i = 0; i < n; i++) { v += (-k * (x - to) - c * v) * hh; x += v * hh; }
    if (Math.abs(v) < 0.002 && Math.abs(x - to) < 0.0005) { x = to; v = 0; done = true; onUpdate(x); onComplete?.(); return; }
    onUpdate(x);
    raf = requestAnimationFrame(step);
  };
  raf = requestAnimationFrame(step);
  return { stop() { if (!done) cancelAnimationFrame(raf); done = true; }, get value() { return x; }, get velocity() { return v; } };
}
const project = (v, d = 0.998) => (v / 1000) * d / (1 - d);
const rubberband = (o, dim, c = 0.55) => (o * dim * c) / (dim + c * Math.abs(o));

// ---------------------------------------------------------------------------
// API + toasts
// ---------------------------------------------------------------------------
async function api(method, url, body) {
  const res = await fetch(url, {
    method,
    headers: body !== undefined ? { 'Content-Type': 'application/json' } : {},
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch { /* empty body */ }
  if (!res.ok) {
    const d = data && data.detail;
    throw new Error(typeof d === 'string' ? d : (Array.isArray(d) ? d.map((x) => x.msg).join('; ') : res.statusText));
  }
  return data;
}

async function act(btn, fn, okMsg) {
  if (btn) { btn.classList.add('busy'); btn.disabled = true; }
  try {
    const r = await fn();
    if (okMsg) toast(okMsg, 'success');
    return r;
  } catch (e) {
    toast(e.message || String(e), 'error');
    return undefined;
  } finally {
    if (btn) { btn.classList.remove('busy'); btn.disabled = false; }
  }
}

const toastHost = $('#toasts');
function toast(message, level = 'info', ms) {
  const el = h('div', { class: `toast ${level}`, role: level === 'error' ? 'alert' : 'status' }, h('i', { class: 'dot' }), h('span', { text: message }));
  while (toastHost.children.length >= 3) toastHost.firstElementChild.remove();
  toastHost.append(el);
  const apply = (p) => { el.style.opacity = clamp(p, 0, 1); el.style.transform = `translateY(${(1 - p) * -14}px) scale(${0.96 + 0.04 * p})`; };
  apply(0);
  let s = spring({ from: 0, to: 1, response: 0.4, onUpdate: apply });
  const life = ms ?? (level === 'error' ? 6000 : 3200);
  setTimeout(() => {
    const from = s.value; s.stop();
    s = spring({ from, to: 0, response: 0.3, onUpdate: apply, onComplete: () => el.remove() });
  }, life);
}

// ---------------------------------------------------------------------------
// Segmented control
// ---------------------------------------------------------------------------
function segmented(el, { value = null, onChange } = {}) {
  const thumb = h('span', { class: 'seg-thumb', 'aria-hidden': 'true' });
  el.prepend(thumb);
  let cur = value, x = null, w = null, anim = null, userUntil = 0;
  const btn = (v) => el.querySelector(`button[data-value="${CSS.escape(String(v))}"]`);
  const apply = () => { thumb.style.transform = `translateX(${x}px)`; thumb.style.width = `${w}px`; };
  function place(animate) {
    $$('button', el).forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.value === String(cur))));
    const b = cur == null ? null : btn(cur);
    if (!b || !b.offsetWidth) { thumb.style.opacity = b ? '' : '0'; return; }
    thumb.style.opacity = '1';
    const tx = b.offsetLeft, tw = b.offsetWidth;
    if (!animate || x == null) { anim?.stop(); x = tx; w = tw; apply(); return; }
    anim?.stop();
    const fx = x, fw = w;
    anim = spring({ from: 0, to: 1, response: 0.32, onUpdate: (p) => { x = fx + (tx - fx) * p; w = fw + (tw - fw) * p; apply(); } });
  }
  el.addEventListener('click', (e) => {
    const b = e.target.closest('button[data-value]');
    if (!b || el.classList.contains('disabled') || b.dataset.value === String(cur)) return;
    const prev = cur;
    cur = b.dataset.value;
    userUntil = performance.now() + 1500;   // the user's choice wins over live state while it settles
    place(true);
    onChange?.(cur, prev);
  });
  new ResizeObserver(() => place(false)).observe(el);
  place(false);
  return {
    get value() { return cur; },
    set(v, animate = true, force = false) {
      if (!force && performance.now() < userUntil) return;
      if (String(v) === String(cur) && v != null) return;
      cur = v; place(animate);
    },
    disable(d) { el.classList.toggle('disabled', !!d); },
    relayout() { place(false); },
  };
}

// ---------------------------------------------------------------------------
// Sheets: side panel (bottom sheet on phones) or centred dialog.
// Drag the header to dismiss; release velocity is projected to decide.
// ---------------------------------------------------------------------------
const scrim = $('#scrim');
const sheetHost = $('#sheets');
const sheetStack = [];

function openSheet({ title, body, footer, kind = 'side', className = '', onClose } = {}) {
  const closeBtn = h('button', { class: 'icon-btn', 'aria-label': 'Close' }, icon('close'));
  const head = h('header', { class: 'sheet-head' }, h('div', { class: 'grabber' }), h('h3', { text: title }), closeBtn);
  const el = h('section', { class: `sheet sheet-${kind} ${className}`, role: 'dialog', 'aria-modal': 'true', 'aria-label': title },
    head, h('div', { class: 'sheet-body' }, body), footer ? h('footer', { class: 'sheet-foot' }, footer) : null);
  sheetHost.append(el);
  const returnFocus = document.activeElement;
  const bottom = () => kind === 'side' && matchMedia('(max-width: 640px)').matches;
  let p = 0, anim = null, closed = false;

  function apply(v) {
    p = v;
    const q = Math.max(0, v);
    if (kind === 'dialog') {
      el.style.opacity = clamp(v, 0, 1);
      el.style.transform = `translate(-50%, -50%) scale(${0.94 + 0.06 * clamp(v, 0, 1.02)})`;
    } else if (bottom()) {
      el.style.transform = `translateY(${(1 - v) * (el.offsetHeight + 24)}px)`;
    } else {
      el.style.transform = `translateX(${(1 - v) * (el.offsetWidth + 24)}px)`;
    }
    if (sheetStack[0] === api_) scrim.style.opacity = clamp(q, 0, 1);
  }
  function animateTo(to, velocity = 0, done) {
    const from = p;
    anim?.stop();
    anim = spring({ from, to, velocity, response: to === 1 ? 0.38 : 0.3, damping: 1, onUpdate: apply, onComplete: done });
  }
  function close() {
    if (closed) return;
    closed = true;
    const i = sheetStack.indexOf(api_);
    if (i >= 0) sheetStack.splice(i, 1);
    animateTo(0, anim?.velocity ?? 0, () => {
      el.remove();
      if (!sheetStack.length) scrim.hidden = true;
    });
    if (!sheetStack.length) {
      const sf = scrim.style.opacity;
      spring({ from: Number(sf) || 0, to: 0, response: 0.3, onUpdate: (v) => { scrim.style.opacity = v; } });
    }
    onClose?.();
    if (returnFocus && document.contains(returnFocus)) returnFocus.focus({ preventScroll: true });
  }
  const api_ = { el, close, body: $('.sheet-body', el) };
  sheetStack.push(api_);
  scrim.hidden = false;
  closeBtn.addEventListener('click', close);

  // Drag to dismiss (grab offset respected; velocity handed to the spring).
  if (kind === 'side') {
    let start = null, hist = [];
    head.addEventListener('pointerdown', (e) => {
      if (e.target.closest('button')) return;
      head.setPointerCapture(e.pointerId);
      anim?.stop();
      start = { x: e.clientX, y: e.clientY, p };
      hist = [{ t: performance.now(), d: 0 }];
    });
    head.addEventListener('pointermove', (e) => {
      if (!start) return;
      const vertical = bottom();
      const size = vertical ? el.offsetHeight + 24 : el.offsetWidth + 24;
      let d = vertical ? e.clientY - start.y : e.clientX - start.x;
      const dd = d + (1 - start.p) * size;
      const eff = dd < 0 ? rubberband(dd, size) : dd;
      apply(1 - eff / size);
      hist.push({ t: performance.now(), d });
      if (hist.length > 6) hist.shift();
    });
    const end = (e) => {
      if (!start) return;
      const vertical = bottom();
      const size = vertical ? el.offsetHeight + 24 : el.offsetWidth + 24;
      const a = hist[0], b = hist[hist.length - 1];
      const vpx = b.t > a.t ? ((b.d - a.d) / (b.t - a.t)) * 1000 : 0;
      const travelled = (1 - p) * size;
      start = null;
      if (travelled + project(vpx) > size * 0.45) { close(); }
      else animateTo(1, -vpx / size);
      void e;
    };
    head.addEventListener('pointerup', end);
    head.addEventListener('pointercancel', end);
  }

  apply(0);
  requestAnimationFrame(() => {
    animateTo(1);
    const first = $('input:not([type=checkbox]), select', el) || closeBtn;
    first.focus({ preventScroll: true });
  });
  return api_;
}

scrim.addEventListener('click', () => sheetStack[sheetStack.length - 1]?.close());

// Risky confirms (anything that makes the robot move) default focus to Cancel and
// ignore a confirm that arrives from a Space press: Space is the stop key.
function confirmDialog({ title, message, confirm = 'Continue', tone = 'primary', risky = false }) {
  return new Promise((resolve) => {
    let result = false;
    const ok = h('button', { class: `btn btn-${tone}`, text: confirm });
    const cancel = h('button', { class: 'btn', text: 'Cancel' });
    const s = openSheet({
      title, kind: 'dialog',
      body: typeof message === 'string' ? h('p', { text: message, style: 'color:var(--text-2)' }) : message,
      footer: [h('span', { class: 'spacer' }), cancel, ok],
      onClose: () => resolve(result),
    });
    cancel.onclick = () => s.close();
    ok.onclick = () => {
      if (risky && Date.now() - lastSpaceAt < 600) return;
      result = true; s.close();
    };
    setTimeout(() => (risky ? cancel : ok).focus(), 50);
  });
}

// ---------------------------------------------------------------------------
// Live state
// ---------------------------------------------------------------------------
let S = null;            // latest server state
let CFG = null;          // persisted config
let logLines = [];       // launcher log
const logListeners = new Set();
let ws = null, wsBackoff = 500, wsOpen = false, rafPending = false;

function connect() {
  ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  ws.onopen = () => { wsOpen = true; wsBackoff = 500; $('#connBanner').hidden = true; };
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.t === 'hello') {
      CFG = m.config;
      logLines = m.log || [];
      S = m;
      initFromConfig();
      scheduleRender();
    } else if (m.t === 'state') {
      S = m;
      scheduleRender();
    } else if (m.t === 'log') {
      logLines.push(...m.lines);
      if (logLines.length > 3000) logLines = logLines.slice(-3000);
      logListeners.forEach((fn) => fn(m.lines));
    } else if (m.t === 'event') {
      toast(m.message, m.level);
    }
  };
  ws.onclose = () => {
    const was = wsOpen;
    wsOpen = false;
    if (was || S) $('#connBanner').hidden = false;
    renderMaster();
    setTimeout(connect, wsBackoff);
    wsBackoff = Math.min(wsBackoff * 1.6, 4000);
  };
}
setInterval(() => { if (wsOpen) ws.send('ping'); }, 15000);

function scheduleRender() {
  if (rafPending) return;
  rafPending = true;
  requestAnimationFrame(() => { rafPending = false; render(); });
}

function render() {
  if (!S) return;
  renderPills();
  renderMaster();
  renderExo();
  renderArms();
  renderPipeline();
  renderCameras();
  renderModels();
  $('#ver').textContent = S.version ? `v${S.version}` : '';
}

const fmtHz = (v) => `${Math.round(v || 0)} Hz`;
const fmtDur = (s) => { s = Math.floor(s || 0); const m = Math.floor(s / 60); return `${m}:${String(s % 60).padStart(2, '0')}`; };
const deg = (r) => `${r >= 0 ? '' : '−'}${Math.abs(r * 180 / Math.PI).toFixed(1)}°`;

function setPill(id, state, value) {
  const el = $(id);
  $('.dot', el).className = `dot ${state}`;
  $('.pill-v', el).textContent = value;
}

function renderPills() {
  const p = S.pipeline, e = S.exo, r = S.robot;
  const phase = p.phase;
  if (phase === 'running') setPill('#pillPipeline', 'ok', p.mode === 'real' ? 'Real' : 'Sim');
  else if (phase === 'starting') setPill('#pillPipeline', 'busy', 'Starting');
  else if (phase === 'stopping') setPill('#pillPipeline', 'busy', 'Stopping');
  else if (phase === 'external') setPill('#pillPipeline', 'ok', 'External');
  else if (phase === 'exited') setPill('#pillPipeline', 'err', 'Exited');
  else if (phase === 'building') setPill('#pillPipeline', 'busy', 'Building');
  else if (phase === 'foreign') setPill('#pillPipeline', 'warn', 'Other stack');
  else if (phase === 'unreachable') setPill('#pillPipeline', '', '—');
  else if (phase === 'build_failed') setPill('#pillPipeline', 'err', 'Build failed');
  else setPill('#pillPipeline', '', 'Off');

  if (e.streaming) setPill('#pillExo', 'ok', fmtHz(e.rx_hz));
  else if (e.usb.status === 'error') setPill('#pillExo', 'err', 'Error');
  else setPill('#pillExo', '', 'No data');

  if (e.forwarding) setPill('#pillTeleop', 'live', `Live ${fmtHz(e.tx_hz)}`);
  else if (p.ws_listening) setPill('#pillTeleop', 'ok', 'Ready');
  else setPill('#pillTeleop', '', 'Offline');

  renderLinkPill();
  if (!r.available) setPill('#pillRobot', 'warn', S.role === 'operator' && !S.link?.robot_connected ? 'Offline' : 'No ROS');
  else if (r.streaming) setPill('#pillRobot', 'ok', fmtHz(r.js_hz));
  else setPill('#pillRobot', '', 'No state');
}

$$('.pill').forEach((p) => p.addEventListener('click', () => {
  const card = document.getElementById(p.dataset.target);
  if (!card) return;
  card.scrollIntoView({ behavior: reduceMotion.matches ? 'auto' : 'smooth', block: 'start' });
  card.classList.remove('flash'); void card.offsetWidth; card.classList.add('flash');
}));

// ---------------------------------------------------------------------------
// Master start / stop
// ---------------------------------------------------------------------------
const master = $('#masterBtn');
let masterBusy = false, lastSpaceAt = 0;

function renderMaster() {
  const live = !!(S && S.exo.forwarding);
  const robotGone = S && S.role === 'operator' && !S.link?.robot_connected;
  const state = !wsOpen || (robotGone && !live) ? 'off' : masterBusy ? 'busy' : live ? 'live' : 'idle';
  if (master.dataset.state !== state) {
    master.dataset.state = state;
    $('use', master).setAttribute('href', live ? '#i-stop' : '#i-play');
    $('.master-label', master).textContent = live ? 'Stop' : 'Start teleop';
    $('.master-kbd', master).hidden = !live;
    $('.master-time', master).hidden = !live;
    master.title = live ? 'Stop forwarding — the arms hold their last pose (Space / Esc)' : 'Start forwarding exoskeleton data to the robot';
  }
  if (live) $('.master-time', master).textContent = fmtDur(S.exo.forward_for);
}

async function stopForwarding() {
  if (!S?.exo.forwarding) return;
  masterBusy = true; renderMaster();
  try { await api('POST', '/api/exo/forward/stop'); toast('Forwarding stopped — arms hold their last pose.', 'info'); }
  catch (e) { toast(e.message, 'error'); }
  finally { masterBusy = false; renderMaster(); }
}

async function startForwarding() {
  const e = S.exo, p = S.pipeline;
  const real = p.mode === 'real' || p.phase === 'external';
  if (real) {
    const sw = e.frame ? `Switches: left ${e.frame.left.switch_up ? 'up' : 'down'}, right ${e.frame.right.switch_up ? 'up' : 'down'}.` : 'No exoskeleton data yet.';
    const ok = await confirmDialog({
      title: 'Start teleoperation?',
      message: h('div', { class: 'form' },
        h('p', { style: 'color:var(--text-2)', text: 'The arms blend from where they are to your pose over about 3 seconds, then follow you. Keep the workspace clear and stand in your starting pose.' }),
        h('p', { style: 'color:var(--text-2)', text: sw }),
        h('p', { class: 'hint', html: 'Stop any time with the red button, <span class="kbd">Space</span> or <span class="kbd">Esc</span>.' })),
      confirm: 'Start', tone: 'primary', risky: true,
    });
    if (!ok) return;
  }
  masterBusy = true; renderMaster();
  try { await api('POST', '/api/exo/forward/start'); toast('Teleop live.', 'success'); }
  catch (err) { toast(err.message, 'error'); }
  finally { masterBusy = false; renderMaster(); }
}

master.addEventListener('click', () => {
  if (!S || !wsOpen) return;
  if (S.exo.forwarding) { stopForwarding(); return; }
  if (Date.now() - lastSpaceAt < 600) return;   // Space is a stop key, never a start key
  startForwarding();
});

let spaceStopped = false;
document.addEventListener('keydown', (e) => {
  const typing = e.target.closest?.('input, textarea, select, [contenteditable]');
  if (e.code === 'Space') lastSpaceAt = Date.now();
  // Esc always stops (it types nothing); Space stops unless it is typing a space.
  if (S?.exo.forwarding && (e.key === 'Escape' || (e.code === 'Space' && !typing))) {
    e.preventDefault();
    if (e.code === 'Space') spaceStopped = true;
    stopForwarding();
    return;
  }
  if (e.key === 'Escape' && sheetStack.length) { e.preventDefault(); sheetStack[sheetStack.length - 1].close(); }
}, true);
// A Space that stopped teleop must not also "click" whatever button has focus.
document.addEventListener('keyup', (e) => {
  if (e.code === 'Space' && spaceStopped) { e.preventDefault(); spaceStopped = false; }
}, true);

// ---------------------------------------------------------------------------
// Exoskeleton card
// ---------------------------------------------------------------------------
async function loadPorts() {
  const sel = $('#selPort');
  const ports = await act(null, () => api('GET', '/api/exo/ports'));
  if (!ports) return;
  const cur = CFG?.exo?.port || 'auto';
  sel.replaceChildren(h('option', { value: 'auto', text: 'Auto-detect exoskeleton' }),
    ...ports.map((p) => h('option', { value: p.device, text: `${p.device}${p.exo ? ' — Qnbot exoskeleton' : p.description ? ` — ${p.description}` : ''}` })));
  sel.value = [...sel.options].some((o) => o.value === cur) ? cur : 'auto';
}
$('#btnPorts').addEventListener('click', loadPorts);
$('#selPort').addEventListener('focus', loadPorts, { once: true });

$('#btnUsb').addEventListener('click', (ev) => {
  const btn = ev.currentTarget;
  const connected = S && S.exo.usb.status !== 'disconnected';
  if (connected) act(btn, () => api('POST', '/api/exo/disconnect'));
  else act(btn, () => api('POST', '/api/exo/connect', { port: $('#selPort').value }), 'Exoskeleton connected.');
});

// ---------------------------------------------------------------------------
// Remote operation: link quality (operator PC <-> robot PC)
// ---------------------------------------------------------------------------
const LINK_LIMITS = { rtt: 150, jitter: 40, loss: 2 };
function gradeLink(rtt, jitter, loss, up) {
  if (!up) return ['err', 'Down'];
  if (rtt > LINK_LIMITS.rtt || jitter > LINK_LIMITS.jitter || loss > LINK_LIMITS.loss) return ['err', 'Too poor'];
  if (rtt > 60 || jitter > 15 || loss > 0.5) return ['warn', 'Usable'];
  return ['ok', 'Good'];
}
function linkNumbers() {
  if (S.role === 'operator') {
    const l = S.link || {}, rs = l.robot_side || {};
    return { up: !!(l.robot_reachable && l.robot_connected), rtt: l.rtt_ms || 0, jitter: l.jitter_ms || 0,
      loss: Math.max(l.ping_loss_pct || 0, rs.loss_pct || 0), rx: rs.rx_hz, age: rs.frame_age_ms };
  }
  if (S.role === 'robot') {
    const r = S.remote || {};
    return { up: !!r.connected, rtt: r.rtt_ms || 0, jitter: r.jitter_ms || 0, loss: r.loss_pct || 0, rx: r.rx_hz, age: r.frame_age_ms, peer: r.peer };
  }
  return null;
}
function renderLinkPill() {
  const pill = $('#pillLink');
  const n = linkNumbers();
  pill.hidden = !n;
  if (!n) return;
  const [tone, word] = gradeLink(n.rtt, n.jitter, n.loss, n.up);
  setPill('#pillLink', tone, n.up ? `${Math.round(n.rtt)} ms` : word);
  $('#robotBanner').hidden = !(S.role === 'operator' && !S.link?.robot_connected && wsOpen);
  if (S.role === 'operator' && S.link?.robot_error) $('#robotBannerText').textContent =
    `${S.link.robot_host}: ${S.link.robot_error}. The robot holds and then stops on its own.`;
}
function renderLink() {
  const n = linkNumbers();
  $('#linkBox').hidden = !n;
  // On the robot PC the exoskeleton is elsewhere: no USB controls here.
  $('#paneUsb').hidden = S.role === 'robot';
  if (!n) return;
  const [tone, word] = gradeLink(n.rtt, n.jitter, n.loss, n.up);
  const g = $('#linkGrade');
  g.className = `chip ${tone}`;
  g.textContent = word;
  $('#linkTitle').textContent = S.role === 'operator' ? `Robot PC · ${S.link?.robot_host || ''}` : `Operator PC${n.peer ? ` · ${n.peer}` : ''}`;
  $('#lkRtt').textContent = n.up ? `${Math.round(n.rtt)} ms` : '—';
  $('#lkJit').textContent = n.up ? `${Math.round(n.jitter)} ms` : '—';
  $('#lkLoss').textContent = n.up ? `${(+n.loss).toFixed(1)}%` : '—';
  $('#lkRxK').textContent = S.role === 'operator' ? 'At robot' : 'Receiving';
  $('#lkRx').textContent = n.rx != null ? fmtHz(n.rx) : '—';
  const note = $('#linkNote');
  note.className = `tool-note${tone === 'err' ? ' err' : ''}`;
  note.textContent = !n.up ? (S.role === 'operator' ? 'No answer from the robot PC.' : 'No exoskeleton data from the operator PC.')
    : tone === 'err' ? `Teleop is refused above ${LINK_LIMITS.rtt} ms round trip, ${LINK_LIMITS.jitter} ms jitter or ${LINK_LIMITS.loss}% loss.`
      : 'If data stops, the arms hold after 0.3 s and teleop stops after 1 s. Joint speed is capped at 1.0 rad/s over the link.';
}

function renderHand(el, hand) {
  const chip = $('[data-role=switch]', el);
  if (!hand) { chip.className = 'chip'; chip.textContent = '—'; $('[data-role=trig]', el).style.transform = 'scaleX(0)'; return; }
  chip.className = `chip ${hand.switch_up ? 'ok' : 'warn'}`;
  chip.textContent = hand.switch_up ? 'Switch up' : 'Switch down';
  $('[data-role=trig]', el).style.transform = `scaleX(${clamp(hand.trigger, 0, 1)})`;
}

function renderExo() {
  const e = S.exo;
  // USB
  const u = e.usb;
  const btnUsb = $('#btnUsb');
  if (!btnUsb.classList.contains('busy')) btnUsb.textContent = u.status === 'disconnected' ? 'Connect' : 'Disconnect';
  const usbNote = $('#usbNote');
  if (u.status === 'error') { usbNote.className = 'note err'; usbNote.textContent = u.error; }
  else if (u.status === 'connected') { usbNote.className = 'note'; usbNote.textContent = `${u.port} · ${fmtHz(u.hz)}${u.hz < 1 ? ' — no frames yet; is the exoskeleton powered?' : ''}`; }
  else if (u.status === 'connecting') { usbNote.className = 'note'; usbNote.textContent = `Opening ${u.port}…`; }
  else { usbNote.className = 'note'; usbNote.textContent = 'Reads the exoskeleton directly over USB. No other app is needed.'; }

  renderLink();

  // Live hands
  const vacuumMode = (S.tool?.left || 'gripper') === 'vacuum';
  $('#handL .meter-label').textContent = vacuumMode ? 'Trigger → vacuum' : 'Trigger';
  const f = e.frame;
  renderHand($('#handL'), f?.left);
  renderHand($('#handR'), f?.right);
  const gate = $('#gateNote');
  if (!e.streaming) { gate.className = 'gate'; gate.textContent = 'Waiting for exoskeleton data.'; }
  else if (e.switch_gate_open) { gate.className = 'gate ok'; gate.textContent = 'Both switches up — the teleop node passes motion through.'; }
  else { gate.className = 'gate warn'; gate.textContent = 'Push both handle switches up to let motion through.'; }

  $('#stIn').textContent = fmtHz(e.rx_hz);
  $('#stOut').textContent = e.forwarding ? fmtHz(e.tx_hz) : 'Gated';
  $('#stTarget').textContent = `${e.target.replace(/^ws:\/\//, '')} · ${S.pipeline.ws_listening ? 'up' : 'down'}`;

  const sub = $('#exoSub');
  if (e.forwarding && e.stalled) { sub.className = 'card-sub err'; sub.textContent = 'Link stalled — the arms are holding'; }
  else if (e.forwarding) { sub.className = 'card-sub'; sub.textContent = `Forwarding · ${fmtDur(e.forward_for)}`; }
  else if (e.error) { sub.className = 'card-sub err'; sub.textContent = e.error; }
  else { sub.className = 'card-sub'; sub.textContent = e.streaming ? `Streaming · ${fmtHz(e.rx_hz)}` : 'Not streaming'; }
}

// ---------------------------------------------------------------------------
// Arms card
// ---------------------------------------------------------------------------
const armUi = {};
for (const armEl of $$('.arm')) {
  const side = armEl.dataset.side;
  const joints = $('[data-role=joints]', armEl);
  const rows = [];
  for (let i = 1; i <= 7; i++) {
    const fill = h('span', { class: 'fill' });
    const tick = h('span', { class: 'tick' });
    const val = h('span', { class: 'jv', text: '—' });
    const row = h('div', { class: 'jrow na' }, h('span', { class: 'jl', text: `J${i}` }), h('div', { class: 'track' }, fill, tick), val);
    joints.append(row);
    rows.push({ row, fill, tick, val });
  }
  const gfill = h('span', { class: 'fill' });
  const gval = h('span', { class: 'jv', text: '—' });
  const grow = h('div', { class: 'jrow na' }, h('span', { class: 'jl', text: 'G' }), h('div', { class: 'track grip' }, gfill), gval);
  joints.append(grow);
  const seg = segmented($('[data-role=lock]', armEl), {
    onChange: async (v, prev) => {
      const r = await act(null, () => api('POST', '/api/robot/lock', { side, locked: v === 'hold' }));
      if (r === undefined) seg.set(prev, true, true);
      else toast(v === 'hold' ? `${side === 'left' ? 'Left' : 'Right'} arm moving to home and holding.` : `${side === 'left' ? 'Left' : 'Right'} arm following the exoskeleton.`, 'info');
    },
  });
  armUi[side] = { rows, grow, gfill, gval, seg };
}

// Left tool: fingers (gripper) or the vacuum rod. The same switch sits in the
// Live model header and in the Arms card; both follow the server's state.
async function changeTool(v, prev) {
  const revert = () => toolSegs.forEach((x) => x.set(prev, true, true));
  if (v === 'gripper' && S.vacuum.on) {
    const ok = await confirmDialog({
      title: 'Turn the vacuum off?',
      message: 'Switching back to the fingers turns the pump off. Anything held by the suction cup will drop.',
      confirm: 'Turn off and switch', tone: 'danger', risky: true,
    });
    if (!ok) { revert(); return; }
    if (await act(null, () => api('POST', '/api/vacuum', { on: false })) === undefined) { revert(); return; }
  }
  const r = await act(null, () => api('POST', '/api/tool', { left: v }));
  if (r === undefined) { revert(); return; }
  toolSegs.forEach((x) => x.set(v, true, true));
  toast(v === 'vacuum' ? 'Left arm: vacuum. While teleop is live, squeeze the left trigger for suction, release to let go.' : 'Left arm: fingers.', 'info', 4500);
}
const toolSegs = $$('[data-role=tool]').map((el) => segmented(el, { onChange: changeTool }));
$('#btnVac').addEventListener('click', (ev) => {
  const on = !S.vacuum.on;
  act(ev.currentTarget, () => api('POST', '/api/vacuum', { on }), on ? 'Vacuum on.' : 'Vacuum off.');
});

$('#btnHome').addEventListener('click', (ev) => act(ev.currentTarget, () => api('POST', '/api/robot/home'), 'Homing both arms. Switch each arm to Follow to resume.'));

function renderTool() {
  const tool = S.tool?.left || 'gripper';
  toolSegs.forEach((x) => { if (x.value !== tool) x.set(tool, false); });
  const vac = tool === 'vacuum';
  const v = S.vacuum || {};
  $('#vacRow').hidden = !vac;
  armUi.left.grow.hidden = vac;               // the rod has no fingers
  const chip = $('#vacChip'), note = $('#vacNote'), btn = $('#btnVac');
  if (!vac) { note.textContent = ''; return; }
  if (!v.connected) { chip.className = 'chip warn'; chip.textContent = v.on ? 'On · ESP32 offline' : 'ESP32 offline'; }
  else if (v.on) { chip.className = 'chip ok'; chip.textContent = 'Vacuum on'; }
  else { chip.className = 'chip'; chip.textContent = 'Vacuum off'; }
  if (!btn.classList.contains('busy')) btn.textContent = v.on ? 'Turn off' : 'Turn on';
  note.className = `tool-note${v.error ? ' err' : ''}`;
  note.textContent = v.error || (S.exo.forwarding ? 'Left trigger: squeeze = suction, release = let go.'
    : 'The left trigger takes over while teleop is live.');
}

function renderArms() {
  renderTool();
  const r = S.robot;
  const sub = $('#armsSub');
  if (!r.available) { sub.className = 'card-sub err'; sub.textContent = r.error || 'ROS 2 not available'; }
  else if (!r.streaming) { sub.className = 'card-sub'; sub.textContent = 'No /joint_states yet — start the pipeline.'; }
  else { sub.className = 'card-sub'; sub.textContent = `/joint_states ${fmtHz(r.js_hz)}${r.bridge_listening ? '' : ' · bridge not listening'}`; }
  const canCommand = r.available && r.bridge_listening;
  $('#btnHome').disabled = !canCommand;

  for (const side of ['left', 'right']) {
    const a = r.arms?.[side];
    const ui = armUi[side];
    ui.seg.disable(!canCommand);
    const want = a?.locked == null ? null : (a.locked ? 'hold' : 'follow');
    if (ui.seg.value !== want) ui.seg.set(want, true);
    for (let i = 0; i < 7; i++) {
      const u = ui.rows[i];
      const pos = a?.pos?.[i];
      const cmd = a?.cmd?.[i];
      if (pos == null) { u.row.classList.add('na'); u.val.textContent = '—'; u.fill.style.transform = 'scaleX(0)'; }
      else {
        u.row.classList.remove('na');
        u.fill.style.transform = `scaleX(${clamp(pos / Math.PI, -1, 1)})`;
        u.val.textContent = deg(pos);
      }
      if (cmd == null) u.tick.className = 'tick';
      else {
        u.tick.style.left = `${50 + clamp(cmd / Math.PI, -1, 1) * 50}%`;
        u.tick.className = `tick on${pos != null && Math.abs(cmd - pos) > 0.2 ? ' lag' : ''}`;
      }
    }
    const g = a?.grip;
    if (g == null) { ui.grow.classList.add('na'); ui.gval.textContent = '—'; ui.gfill.style.transform = 'scaleX(0)'; }
    else {
      ui.grow.classList.remove('na');
      ui.gfill.style.transform = `scaleX(${clamp(g / 0.044, 0, 1)})`;
      ui.gval.textContent = `${(g * 1000).toFixed(0)} mm`;
    }
  }
}

// ---------------------------------------------------------------------------
// Pipeline card
// ---------------------------------------------------------------------------
const segMode = segmented($('#segMode'), {
  onChange: (v) => saveLaunch({ mode: v }),
});
let saveTimer = null;
function saveLaunch(patch) {
  CFG.launch = { ...CFG.launch, ...patch };
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => act(null, () => api('PUT', '/api/config', { launch: patch })), 250);
}

const OPTS = [
  { k: 'waveshare', t: 'bool', label: 'Waveshare USB-CAN-FD', hint: 'Configure CAN-FD on the adapters at launch' },
  { k: 'right_can', t: 'text', label: 'Right arm CAN' },
  { k: 'left_can', t: 'text', label: 'Left arm CAN' },
  { k: 'can_bitrate', t: 'num', label: 'Bitrate', step: 1 },
  { k: 'can_data_bitrate', t: 'num', label: 'Data bitrate (FD)', step: 1 },
  { k: 'gripper_scale', t: 'num', label: 'Gripper scale', step: 0.01 },
  { k: 'ws_port', t: 'num', label: 'Teleop WebSocket port', step: 1 },
  { k: 'joint_speed', t: 'num', label: 'Max joint speed (rad/s)', hint: 'Capped at 1.0 when operated from another site', step: 0.1 },
  { k: 'invert_left_j6_j7', t: 'bool', label: 'Invert left J6 / J7' },
  { k: 'reverse_left_grip', t: 'bool', label: 'Reverse left gripper' },
];

function buildOptions() {
  const host = $('#opts');
  host.replaceChildren();
  for (const o of OPTS) {
    const id = `opt-${o.k}`;
    const v = CFG.launch[o.k];
    let control;
    if (o.t === 'bool') {
      const input = h('input', { type: 'checkbox', id, role: 'switch' });
      input.checked = !!v;
      input.addEventListener('change', () => saveLaunch({ [o.k]: input.checked }));
      control = h('span', { class: 'switch' }, input, h('span'));
    } else if (o.t === 'tri') {
      control = h('div', { class: 'seg seg-xs', role: 'group' }, h('button', { 'data-value': 'auto', text: 'Auto' }), h('button', { 'data-value': 'on', text: 'On' }), h('button', { 'data-value': 'off', text: 'Off' }));
      const sv = v === true ? 'on' : v === false ? 'off' : 'auto';
      requestAnimationFrame(() => segmented(control, { value: sv, onChange: (x) => saveLaunch({ [o.k]: x === 'on' ? true : x === 'off' ? false : null }) }));
    } else {
      const input = h('input', { class: 'input', id, type: o.t === 'num' ? 'number' : 'text', step: o.step, value: v ?? '', inputmode: o.t === 'num' ? 'decimal' : null, spellcheck: 'false' });
      input.addEventListener('change', () => {
        const val = o.t === 'num' ? Number(input.value) : input.value.trim();
        if (o.t === 'num' && !Number.isFinite(val)) { input.classList.add('invalid'); return; }
        input.classList.remove('invalid');
        saveLaunch({ [o.k]: val });
      });
      control = input;
    }
    host.append(h('div', { class: 'opt' }, h('label', { for: id }, o.label, o.hint ? h('small', { text: o.hint }) : null), control));
  }
}

const pipeBtn = $('#btnPipe');
const pipeNowBtn = $('#btnPipeNow');
async function buildStack(btn) {
  const r = await act(btn, () => api('POST', '/api/pipeline/build'));
  if (r) { toast('Building the robot stack…', 'info'); openLogs(''); }
}

pipeBtn.addEventListener('click', async () => {
  const p = S.pipeline;
  if (!p.built && !p.running && !p.building) { buildStack(pipeBtn); return; }
  if (p.running) {
    const real = p.mode === 'real';
    await act(pipeBtn, () => api('POST', '/api/pipeline/stop', { home_first: real }), real ? 'Arms homed, pipeline stopped.' : 'Pipeline stopped.');
    return;
  }
  if (CFG.launch.mode === 'real') {
    const ok = await confirmDialog({
      title: 'Start on real hardware?',
      message: `Motors on ${CFG.launch.right_can} / ${CFG.launch.left_can} will be enabled and the bridge homes both arms as it starts. Keep the workspace clear.`,
      confirm: 'Start pipeline', tone: 'danger', risky: true,
    });
    if (!ok) return;
  }
  const r = await act(pipeBtn, () => api('POST', '/api/pipeline/start', { launch: CFG.launch }));
  if (r) toast('Starting the robot stack… about 5 seconds.', 'info');
});
pipeNowBtn.addEventListener('click', async () => {
  const ok = await confirmDialog({
    title: 'Stop without homing?',
    message: 'The controllers shut down where the arms are now. On real hardware the arms may drop when the motors are disabled — support them first.',
    confirm: 'Stop now', tone: 'danger', risky: true,
  });
  if (ok) act(pipeNowBtn, () => api('POST', '/api/pipeline/stop', { home_first: false }), 'Pipeline stopped.');
});

function renderPipeline() {
  const p = S.pipeline;
  $('#robotUnbuilt').hidden = p.built || p.building;
  segMode.disable(p.running || p.building);
  if (p.running && p.mode && segMode.value !== p.mode) segMode.set(p.mode, false);

  const sub = $('#pipeSub');
  const phaseText = {
    starting: 'Starting…', running: 'Running', stopping: 'Stopping…', building: 'Building…',
    exited: `Exited (code ${p.exit_code}) — see Logs`, build_failed: 'Build failed — see Logs',
    external: 'Running outside this console', stopped: p.built ? 'Stopped' : 'Not built yet',
    foreign: 'Another robot stack is running',
  }[p.phase] || p.phase;
  sub.className = `card-sub${p.phase === 'exited' || p.phase === 'build_failed' ? ' err' : ''}`;
  sub.textContent = p.running
    ? `${phaseText} · ${p.mode === 'real' ? 'real hardware' : 'simulation'} · ${p.adopted ? 'started earlier' : fmtDur(p.uptime)}`
    : phaseText;

  // Another workspace's robot nodes (e.g. a pick stack's ros2_control): never touched
  // from here, but they block Start, and running both at once is dangerous.
  const foreign = p.foreign || [];
  $('#foreignWarn').hidden = !foreign.length;
  if (foreign.length) {
    const who = foreign.map((f) => `${f.label} (pid ${f.pid}, ${f.where})`).join(', ');
    $('#foreignText').innerHTML = '';
    $('#foreignText').append(
      h('strong', { text: p.running ? 'Two robot stacks are running at once. ' : 'Another robot stack is running. ' }),
      `${who}. ` + (p.running
        ? 'Both publish /joint_states and can command the arms — stop one of them.'
        : 'Stop it first: two stacks on one robot fight over the arms. This page never stops another workspace’s processes.'));
  }

  if (!pipeBtn.classList.contains('busy')) {
    if (p.running) {
      pipeBtn.textContent = p.mode === 'real' ? 'Home & stop' : 'Stop pipeline';
      pipeBtn.className = 'btn btn-danger grow';
    } else if (!p.built || p.building) {
      pipeBtn.textContent = p.building ? 'Building…' : 'Build robot stack';
      pipeBtn.className = 'btn btn-tinted grow';
    } else {
      pipeBtn.textContent = 'Start pipeline';
      pipeBtn.className = 'btn btn-primary grow';
    }
    pipeBtn.disabled = p.building || p.phase === 'stopping' || (!p.running && (p.phase === 'external' || p.phase === 'foreign'));
  }
  pipeNowBtn.hidden = !(p.running && p.mode === 'real');

  // Components
  const list = $('#compList');
  const items = Object.entries(p.components || {});
  const sig = items.map(([k, c]) => `${k}:${c.up}:${c.pid}:${(c.foreign || []).map((f) => f.pid).join(',')}`).join('|') + p.phase + p.steps.join();
  if (list.dataset.sig !== sig) {
    list.dataset.sig = sig;
    list.replaceChildren(...items.map(([k, c]) => {
      const st = c.up ? 'ok' : (p.phase === 'starting' ? 'busy' : (p.running ? 'err' : ''));
      const step = k;
      return h('li', {},
        h('i', { class: `dot ${st}` }),
        h('span', { class: 'c-label', text: c.label }),
        c.pid ? h('span', { class: 'c-meta', text: `pid ${c.pid}` }) : null,
        (c.foreign || []).length ? h('span', { class: 'chip warn', title: c.foreign.map((f) => `pid ${f.pid} from ${f.where}`).join(', '),
          text: `+ ${c.foreign[0].where}` }) : null,
        step && p.steps.includes(step) ? h('button', { class: 'c-log', text: 'Log', onclick: () => openLogs(step) }) : null);
    }));
  }

  // CAN
  const can = $('#canList');
  const csig = JSON.stringify(S.can);
  if (can.dataset.sig !== csig) {
    can.dataset.sig = csig;
    const rate = (b) => (b >= 1e6 ? `${b / 1e6}M` : b >= 1e3 ? `${b / 1e3}k` : `${b}`);
    can.replaceChildren(...(S.can || []).map((c) => {
      const tone = !c.up ? 'err' : c.state && c.state !== 'ERROR-ACTIVE' ? 'warn' : 'ok';
      return h('span', { class: `chip ${tone}`, title: c.state || '' }, h('b', { text: c.name }),
        ` ${c.up ? 'up' : 'down'}${c.fd ? ' · FD' : ''}${c.bitrate ? ` · ${rate(c.bitrate)}${c.dbitrate ? `/${rate(c.dbitrate)}` : ''}` : ''}${c.state && c.state !== 'ERROR-ACTIVE' ? ` · ${c.state}` : ''}`);
    }));
    if (!S.can?.length) can.append(h('span', { class: 'chip', text: 'No CAN interfaces' }));
  }
}

$('#btnLogs').addEventListener('click', () => openLogs(''));
$('#btnBuild').addEventListener('click', (ev) => buildStack(ev.currentTarget));

// ---------------------------------------------------------------------------
// Logs sheet
// ---------------------------------------------------------------------------
function classify(line) {
  if (/error|traceback|exception|failed|\[ERROR\]/i.test(line)) return 'e';
  if (/warn|\[WARN/i.test(line)) return 'w';
  if (/^\$ |Starting:|All components started/.test(line)) return 'c';
  return '';
}
function openLogs(step = '') {
  const steps = S?.pipeline.steps || [];
  const tabs = h('div', { class: 'seg seg-sm', role: 'tablist' }, h('button', { 'data-value': '', text: 'Launcher' }), ...steps.map((s) => h('button', { 'data-value': s, text: S.pipeline.components?.[s]?.label || s })));
  const pre = h('pre', { class: 'logview', tabindex: '0' });
  let current = step, timer = null, stick = true;
  pre.addEventListener('scroll', () => { stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 24; });
  const fill = (lines) => {
    pre.replaceChildren(...lines.map((l) => { const c = classify(l); return c ? h('span', { class: c, text: `${l}\n` }) : document.createTextNode(`${l}\n`); }));
    if (stick) pre.scrollTop = pre.scrollHeight;
  };
  const onLive = (lines) => {
    if (current !== '') return;
    for (const l of lines) { const c = classify(l); pre.append(c ? h('span', { class: c, text: `${l}\n` }) : document.createTextNode(`${l}\n`)); }
    while (pre.childNodes.length > 3000) pre.firstChild.remove();
    if (stick) pre.scrollTop = pre.scrollHeight;
  };
  async function load() {
    clearInterval(timer);
    if (current === '') { fill(logLines.length ? logLines : ['No launcher output yet. Start the pipeline to see logs here.']); return; }
    const pull = async () => { try { const r = await api('GET', `/api/pipeline/log?step=${encodeURIComponent(current)}&lines=600`); fill(r.lines); } catch (e) { fill([e.message]); } };
    await pull();
    timer = setInterval(pull, 1000);
  }
  logListeners.add(onLive);
  openSheet({
    title: 'Logs', className: 'sheet-logs',
    body: [h('div', { class: 'log-tabs' }, tabs), pre],
    onClose: () => { clearInterval(timer); logListeners.delete(onLive); },
  });
  requestAnimationFrame(() => segmented(tabs, { value: step, onChange: (v) => { current = v; stick = true; load(); } }));
  load();
}

// ---------------------------------------------------------------------------
// Settings sheet
// ---------------------------------------------------------------------------
function openSettings() {
  const tgtIn = h('input', { class: 'input', value: CFG.exo?.target || '', placeholder: `ws://127.0.0.1:${CFG.launch.ws_port} (from launch options)`, spellcheck: 'false' });
  const err = h('p', { class: 'err-text' });
  const themeSeg = h('div', { class: 'seg', role: 'group' }, h('button', { 'data-value': 'auto', text: 'Automatic' }), h('button', { 'data-value': 'light', text: 'Light' }), h('button', { 'data-value': 'dark', text: 'Dark' }));
  let theme = 'auto';
  try { theme = localStorage.getItem('oarm.theme') || 'auto'; } catch { /* private mode */ }
  const save = h('button', { class: 'btn btn-primary', text: 'Save' });
  const cancel = h('button', { class: 'btn', text: 'Cancel' });
  const s = openSheet({
    title: 'Settings',
    body: h('div', { class: 'form' },
      h('label', { class: 'f' }, 'Teleop node address', tgtIn, h('span', { class: 'hint', text: 'Where exoskeleton data is forwarded. Leave empty to use the launch port on this machine.' })),
      h('div', { class: 'f', style: 'display:flex;flex-direction:column;gap:6px;font-size:.75rem;font-weight:600;color:var(--text-2)' }, 'Appearance', themeSeg),
      h('div', { class: 'group', style: 'padding:12px;font-size:.8125rem;color:var(--text-2)' },
        h('div', { html: '<span class="kbd">Space</span> or <span class="kbd">Esc</span> stops forwarding. The arms hold their last commanded pose — this is not a hardware E-stop.' })),
      err),
    footer: [h('span', { class: 'spacer' }), cancel, save],
  });
  requestAnimationFrame(() => segmented(themeSeg, { value: theme, onChange: (v) => { theme = v; applyTheme(v); } }));
  cancel.onclick = () => s.close();
  save.onclick = () => act(save, async () => {
    err.textContent = '';
    try {
      CFG = await api('PUT', '/api/config', { teleop_target: tgtIn.value });
      s.close();
      toast('Settings saved.', 'success');
    } catch (e) { err.textContent = e.message; }
  });
}
$('#btnSettings').addEventListener('click', openSettings);

function applyTheme(v) {
  try { localStorage.setItem('oarm.theme', v); } catch { /* ignore */ }
  if (v === 'light' || v === 'dark') document.documentElement.dataset.theme = v;
  else delete document.documentElement.dataset.theme;
}

// ---------------------------------------------------------------------------
// Cameras
// ---------------------------------------------------------------------------
const camGrid = $('#camGrid');
const tiles = new Map();   // id -> {el, img, ws, url, ...}
let layout = 'grid', focusId = null;
try { layout = localStorage.getItem('oarm.layout') || 'grid'; focusId = localStorage.getItem('oarm.focus'); } catch { /* ignore */ }
camGrid.dataset.layout = layout;
segmented($('#segLayout'), {
  value: layout,
  onChange: (v) => { layout = v; camGrid.dataset.layout = v; try { localStorage.setItem('oarm.layout', v); } catch { /* ignore */ } updateFocus(); },
});
$('#btnAddCam').addEventListener('click', () => openCameraSheet());

const addTile = h('button', { class: 'cam-add', onclick: () => openCameraSheet() },
  h('span', { class: 'plus' }, icon('plus')), 'Add a camera', h('small', { text: 'USB, RealSense or a stream URL' }));

// On the operator PC (robot at another site) tiles ask for H.264 and decode it
// with WebCodecs: ~1 Mbit/s instead of 4–8 per camera. On this PC, JPEG.
const canH264 = typeof window.VideoDecoder === 'function' && typeof window.EncodedVideoChunk === 'function';

function connectStream(t) {
  if (t.ws) return;
  const h264 = S?.role === 'operator' && canH264 && !t.h264Off;
  t.mode = h264 ? 'h264' : 'jpeg';
  const sock = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/camera/${t.id}${h264 ? '?codec=h264' : ''}`);
  sock.binaryType = h264 ? 'arraybuffer' : 'blob';
  sock.onmessage = (ev) => {
    t.bytes = (t.bytes || 0) + (ev.data.byteLength ?? ev.data.size ?? ev.data.length ?? 0);
    if (t.mode === 'jpeg') {
      // Decode off-screen, then draw in one step: the tile never shows a blank or
      // half-loaded frame. Frames that arrive while one is decoding are skipped.
      t.pending = ev.data;
      if (!t.decoding) drawFrames(t);
      return;
    }
    if (typeof ev.data === 'string') {
      const m = JSON.parse(ev.data);
      if (m.type === 'config') { t.encoder = m.encoder; setupDecoder(t, m.codec); }
      else if (m.type === 'error') { t.h264Off = true; sock.close(); }   // reconnects as JPEG
      return;
    }
    decodeH264(t, ev.data);
  };
  sock.onclose = () => {
    closeDecoder(t);
    if (t.ws === sock) { t.ws = null; if (tiles.has(t.id) && t.wantStream) setTimeout(() => t.wantStream && connectStream(t), 1000); }
  };
  t.ws = sock;
}

// Falls back to JPEG for good (this tile) if the browser can't decode it,
// e.g. Chromium builds without H.264, or after repeated decoder errors.
function h264Fallback(t) {
  t.h264Off = true;
  closeDecoder(t);
  t.ws?.close();
}

async function setupDecoder(t, codec) {
  closeDecoder(t);
  t.codec = codec;
  t.needKey = true;
  try {
    const { supported } = await VideoDecoder.isConfigSupported({ codec, optimizeForLatency: true });
    if (!supported) throw new Error(`${codec} not supported`);
  } catch {
    h264Fallback(t);
    return;
  }
  if (!t.ws || t.codec !== codec) return;       // closed or reconfigured meanwhile
  const dec = new VideoDecoder({
    output: (frame) => {
      if (t.canvas.width !== frame.displayWidth || t.canvas.height !== frame.displayHeight) {
        t.canvas.width = frame.displayWidth;
        t.canvas.height = frame.displayHeight;
      }
      t.ctx.drawImage(frame, 0, 0);
      frame.close();
      t.canvas.hidden = false;
    },
    error: () => {      // e.g. a corrupt access unit: rebuild and wait for a keyframe
      if (t.decoder !== dec) return;
      t.decoder = null;
      if ((t.decErrors = (t.decErrors || 0) + 1) > 3) { h264Fallback(t); return; }
      setTimeout(() => t.ws && t.codec && setupDecoder(t, t.codec), 0);
    },
  });
  try {
    dec.configure({ codec, optimizeForLatency: true });
  } catch {
    h264Fallback(t);
    return;
  }
  t.decoder = dec;
  requestKey(t);      // the keyframe that came with 'config' arrived while we were checking support
}

function closeDecoder(t) {
  const d = t.decoder;
  t.decoder = null;
  if (d && d.state !== 'closed') { try { d.close(); } catch { /* already closed */ } }
}

function requestKey(t) {
  if (t.ws && t.ws.readyState === 1) t.ws.send('key');
}

function decodeH264(t, buf) {
  const d = t.decoder;
  if (!d || d.state !== 'configured') return;
  const u8 = new Uint8Array(buf);
  const key = u8[0] === 1;
  if (t.needKey && !key) return;
  if (!key && d.decodeQueueSize > 3) { t.needKey = true; requestKey(t); return; }   // screen behind: jump to a fresh keyframe
  t.needKey = false;
  d.decode(new EncodedVideoChunk({ type: key ? 'key' : 'delta', timestamp: Math.round(performance.now() * 1000), data: u8.subarray(1) }));
}

// Measured bitrate per tile, shown next to fps / size.
setInterval(() => {
  for (const t of tiles.values()) { t.kbps = Math.round(((t.bytes || 0) * 8) / 1000); t.bytes = 0; }
}, 1000);
async function drawFrames(t) {
  t.decoding = true;
  while (t.pending) {
    const blob = t.pending;
    t.pending = null;
    try {
      const bmp = await createImageBitmap(blob);
      if (t.canvas.width !== bmp.width || t.canvas.height !== bmp.height) {
        t.canvas.width = bmp.width;
        t.canvas.height = bmp.height;
      }
      t.ctx.drawImage(bmp, 0, 0);
      bmp.close();
      t.canvas.hidden = false;
    } catch { /* a corrupt frame: keep the previous one */ }
  }
  t.decoding = false;
}

function disconnectStream(t) {
  t.wantStream = false;
  if (t.ws) { const s = t.ws; t.ws = null; s.close(); }
}

function makeTile(cam) {
  const canvas = h('canvas', { class: 'cam-canvas', hidden: true, role: 'img', 'aria-label': cam.name });
  const emptyText = h('span');
  const empty = h('div', { class: 'cam-empty' }, icon('camera'), emptyText);
  const dot = h('i', { class: 'dot' });
  const name = h('span', { class: 'name' });
  const meta = h('span', { class: 'meta' });
  const powerBtn = h('button', { title: 'Turn off', 'aria-label': 'Turn camera on or off' }, icon('power'));
  const el = h('figure', { class: 'cam', tabindex: '0', dataset: { id: cam.id } },
    canvas, empty,
    h('figcaption', { class: 'cam-label' }, dot, name, meta),
    h('div', { class: 'cam-actions' },
      powerBtn,
      h('button', { title: 'Edit', 'aria-label': 'Edit camera', onclick: (e) => { e.stopPropagation(); openCameraSheet(tiles.get(cam.id).cam); } }, icon('edit')),
      h('button', { title: 'Full screen', 'aria-label': 'Full screen', onclick: (e) => { e.stopPropagation(); el.requestFullscreen?.(); } }, icon('expand'))));
  const t = { id: cam.id, el, canvas, ctx: canvas.getContext('2d', { alpha: false }), empty, emptyText, dot, name, meta, powerBtn, cam,
    ws: null, pending: null, decoding: false, wantStream: false };
  powerBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    act(null, () => api('PUT', `/api/cameras/${cam.id}`, { enabled: !t.cam.enabled }));
  });
  el.addEventListener('click', () => { if (layout === 'focus') { focusId = cam.id; try { localStorage.setItem('oarm.focus', cam.id); } catch { /* ignore */ } updateFocus(); } });
  el.addEventListener('dblclick', () => (document.fullscreenElement ? document.exitFullscreen() : el.requestFullscreen?.()));
  return t;
}

function updateFocus() {
  const ids = [...tiles.keys()];
  if (!ids.includes(focusId)) focusId = ids[0] ?? null;
  for (const [id, t] of tiles) t.el.classList.toggle('focused', layout === 'focus' && id === focusId);
}

const statusText = {
  off: 'Camera off', starting: 'Connecting…', missing: 'Not connected', busy: 'Camera busy', error: 'Camera error', live: '',
  unsupported: 'Not a video stream',
};

function renderCameras() {
  const cams = S.cameras || [];
  $('#camCount').textContent = cams.length ? String(cams.length) : '';
  const seen = new Set();
  for (const cam of cams) {
    seen.add(cam.id);
    let t = tiles.get(cam.id);
    if (!t) { t = makeTile(cam); tiles.set(cam.id, t); camGrid.insertBefore(t.el, addTile.isConnected ? addTile : null); }
    t.cam = cam;
    t.name.textContent = cam.name;
    const live = cam.status === 'live';
    t.dot.className = `dot ${live ? 'ok' : cam.status === 'starting' ? 'busy' : cam.status === 'off' ? '' : 'err'}`;
    const rate = t.kbps ? ` · ${t.mode === 'h264' ? 'H.264 ' : ''}${t.kbps >= 1000 ? `${(t.kbps / 1000).toFixed(1)} Mbit/s` : `${t.kbps} kbit/s`}` : '';
    t.meta.textContent = live ? `${Math.round(cam.fps_actual)} fps · ${cam.actual_width}×${cam.actual_height}${S.role === 'operator' ? rate : ''}` : (statusText[cam.status] ?? cam.status);
    t.el.classList.toggle('wide', live && cam.actual_width / Math.max(1, cam.actual_height) > 1.5);
    t.powerBtn.title = cam.enabled ? 'Turn off' : 'Turn on';
    t.powerBtn.style.color = cam.enabled ? '' : '#ff9f95';
    if (cam.enabled && live) { t.wantStream = true; connectStream(t); }
    if (!cam.enabled) { disconnectStream(t); t.canvas.hidden = true; }
    const showEmpty = !live || t.canvas.hidden;
    t.empty.hidden = !showEmpty;
    if (showEmpty) {
      const fix = cam.suggest ? h('button', {
        class: 'btn btn-tinted', style: 'margin-top:6px',
        onclick: (e) => {
          e.stopPropagation();
          const g = cam.suggest;
          act(e.currentTarget, () => api('PUT', `/api/cameras/${cam.id}`, { source: g.source, fourcc: g.fourcc, width: g.width, height: g.height }),
            `${cam.name} switched to the colour stream.`);
        },
      }, 'Use colour stream') : null;
      const sig = `${cam.status}|${cam.error}|${!!cam.suggest}`;
      if (t.emptyText.dataset.sig !== sig) {   // rebuild only on change, so the button stays clickable
        t.emptyText.dataset.sig = sig;
        t.emptyText.replaceChildren(...[h('div', { text: statusText[cam.status] || 'Waiting for frames…' }),
          cam.error && !cam.suggest ? h('div', { class: 'err', text: cam.error }) : null,
          cam.suggest ? h('div', { class: 'err', text: 'This is the depth stream, which can’t be shown as video.' }) : null,
          fix].filter(Boolean));
      }
      if (!live) t.canvas.hidden = true;
    }
  }
  for (const [id, t] of tiles) {
    if (!seen.has(id)) { disconnectStream(t); t.el.remove(); tiles.delete(id); }
  }
  if (!addTile.isConnected) camGrid.append(addTile);
  addTile.hidden = cams.length > 0 && layout === 'focus';
  updateFocus();
}

function slug(s) { return (s || 'camera').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_|_$/g, '').slice(0, 32) || 'camera'; }

function openCameraSheet(existing = null) {
  const editing = !!existing;
  const spec = existing ? { ...existing } : { name: '', source: '', width: 640, height: 480, fps: 30, fourcc: 'MJPG', rotate: 0, mirror: false, enabled: true, anti_flicker: '' };
  const nameIn = h('input', { class: 'input', value: spec.name, placeholder: 'left_camera', maxlength: '40', spellcheck: 'false' });
  const srcIn = h('input', { class: 'input', value: spec.source, placeholder: '/dev/v4l/by-path/…  or  rtsp://…', spellcheck: 'false' });
  const presets = ['640x480', '1280x720', '1920x1080'];
  const resKey = `${spec.width}x${spec.height}`;
  const resSel = h('select', { class: 'input' }, ...presets.map((p) => h('option', { value: p, text: p.replace('x', ' × ') })), h('option', { value: 'custom', text: 'Custom…' }));
  resSel.value = presets.includes(resKey) ? resKey : 'custom';
  const wIn = h('input', { class: 'input', type: 'number', value: spec.width, min: 16, max: 4096 });
  const hIn = h('input', { class: 'input', type: 'number', value: spec.height, min: 16, max: 4096 });
  const custom = h('div', { class: 'two' }, h('label', { class: 'f' }, 'Width', wIn), h('label', { class: 'f' }, 'Height', hIn));
  custom.hidden = resSel.value !== 'custom';
  resSel.addEventListener('change', () => { custom.hidden = resSel.value !== 'custom'; if (resSel.value !== 'custom') { const [w, hh] = resSel.value.split('x'); wIn.value = w; hIn.value = hh; } });
  const fpsSel = h('select', { class: 'input' }, ...[15, 30, 60].map((f) => h('option', { value: f, text: `${f} fps` })));
  fpsSel.value = String([15, 30, 60].includes(spec.fps) ? spec.fps : 30);
  const fmtSeg = h('div', { class: 'seg', role: 'group' }, h('button', { 'data-value': 'MJPG', text: 'MJPG' }), h('button', { 'data-value': 'YUYV', text: 'YUYV' }), h('button', { 'data-value': 'AUTO', text: 'Auto' }));
  const rotSeg = h('div', { class: 'seg', role: 'group' }, ...[0, 90, 180, 270].map((r) => h('button', { 'data-value': String(r), text: `${r}°` })));
  const flickSeg = h('div', { class: 'seg', role: 'group' }, h('button', { 'data-value': '50', text: '50 Hz' }), h('button', { 'data-value': '60', text: '60 Hz' }),
    h('button', { 'data-value': 'off', text: 'Off' }), h('button', { 'data-value': 'camera', text: 'Camera' }));
  let flickCtl;
  const mirror = h('input', { type: 'checkbox', role: 'switch' });
  mirror.checked = !!spec.mirror;
  const err = h('p', { class: 'err-text' });

  const devList = h('div', { class: 'group' }, h('div', { class: 'group-empty', text: 'Looking for cameras…' }));
  const refresh = h('button', { class: 'btn btn-plain', type: 'button' }, icon('refresh'), 'Refresh');
  let fmtCtl, rotCtl;

  function pick(row, d) {
    $$('.group-row', devList).forEach((r) => r.classList.remove('selected'));
    row.classList.add('selected');
    srcIn.value = d.source;
    if (!nameIn.value || nameIn.dataset.auto === '1') { nameIn.value = d.name; nameIn.dataset.auto = '1'; }
    if (d.sizes?.length) {
      // Offer only what this camera supports; default to 1280x720, else 640x480, else the largest.
      resSel.replaceChildren(...d.sizes.map(([w, hh]) => h('option', { value: `${w}x${hh}`, text: `${w} × ${hh}` })),
        h('option', { value: 'custom', text: 'Custom…' }));
      const keys = d.sizes.map(([w, hh]) => `${w}x${hh}`);
      resSel.value = ['1280x720', '640x480'].find((k) => keys.includes(k)) || keys[keys.length - 1];
      const [w, hh] = resSel.value.split('x'); wIn.value = w; hIn.value = hh; custom.hidden = true;
    } else if (d.width && d.height) {
      const k = `${d.width}x${d.height}`;
      if (![...resSel.options].some((o) => o.value === k)) resSel.insertBefore(h('option', { value: k, text: k.replace('x', ' × ') }), resSel.lastElementChild);
      resSel.value = k;
      wIn.value = d.width; hIn.value = d.height; custom.hidden = true;
    }
    if (d.fps) fpsSel.value = String([15, 30, 60].includes(d.fps) ? d.fps : 30);
    if (d.fourcc && fmtCtl) fmtCtl.set(d.fourcc);
  }
  nameIn.addEventListener('input', () => { nameIn.dataset.auto = '0'; });

  async function discover() {
    devList.replaceChildren(h('div', { class: 'group-empty', text: 'Looking for cameras…' }));
    let r;
    try { r = await api('GET', '/api/cameras/discover'); } catch (e) { devList.replaceChildren(h('div', { class: 'group-empty', text: e.message })); return; }
    if (!spec.anti_flicker && r.anti_flicker_default) { spec.anti_flicker = r.anti_flicker_default; flickCtl?.set(r.anti_flicker_default, false, true); }
    const rows = [];
    for (const m of r.lelab || []) {
      if (!m.present) continue;
      const d = { source: m.source, name: m.name, width: m.width, height: m.height, fps: m.fps };
      const row = h('button', { class: 'group-row', type: 'button', disabled: !!m.added_as && !editing },
        h('span', { class: 'gi' }, icon('camera')),
        h('span', { class: 'gt' }, h('b', { text: m.name }), h('span', { text: `From leLab · ${m.source.replace('/dev/v4l/by-path/', 'by-path/')}` })),
        m.added_as ? h('span', { class: 'chip', text: 'Added' }) : h('span', { class: 'chip info', text: 'leLab' }));
      row.addEventListener('click', () => pick(row, d));
      rows.push(row);
    }
    for (const dv of r.devices || []) {
      const named = dv.named[0]?.replace('/dev/', '');
      const nice = named || dv.label || 'Camera';
      const d = { source: dv.suggested_source, name: slug(named || nice), sizes: dv.sizes,
        fourcc: dv.formats.includes('MJPG') ? 'MJPG' : dv.formats.includes('YUYV') ? 'YUYV' : 'AUTO' };
      const depth = dv.kind === 'depth';   // OpenCV can't open depth-only nodes
      const badge = dv.added_as ? h('span', { class: 'chip', text: 'Added' })
        : dv.holders.length ? h('span', { class: 'chip warn', title: dv.holders.map((x) => `${x.name} (${x.pid})`).join(', '), text: 'In use' })
          : depth ? h('span', { class: 'chip', title: 'Depth (Z16) can’t be shown as video. Pick this camera’s colour stream.', text: 'Depth — no video' })
            : dv.kind === 'ir' ? h('span', { class: 'chip', text: 'Infrared' }) : null;
      const row = h('button', { class: 'group-row', type: 'button', disabled: depth || (!!dv.added_as && !editing) },
        h('span', { class: 'gi' }, icon('camera')),
        h('span', { class: 'gt' }, h('b', { text: `${nice}${dv.kind === 'color' && dv.label === 'Intel RealSense' ? ' (colour)' : ''}` }), h('span', { text: `${dv.node} · ${dv.formats.map((f) => f.trim()).join(', ')}` })),
        badge);
      row.addEventListener('click', () => pick(row, d));
      rows.push(row);
    }
    devList.replaceChildren(...(rows.length ? rows : [h('div', { class: 'group-empty', text: 'No cameras found. Plug one in and refresh, or enter a stream URL below.' })]));
  }
  refresh.addEventListener('click', discover);

  const submit = h('button', { class: 'btn btn-primary', text: editing ? 'Save' : 'Add camera' });
  const cancel = h('button', { class: 'btn', text: 'Cancel' });
  const remove = editing ? h('button', { class: 'btn btn-destructive-plain', text: 'Remove camera' }) : null;

  const s = openSheet({
    title: editing ? `Edit ${existing.name}` : 'Add camera',
    body: [
      h('div', {}, h('div', { class: 'section-title' }, h('span', { text: 'Detected' }), refresh), devList,
        h('p', { class: 'note', style: 'margin-top:8px', text: 'by-path sources follow the USB port, which stays stable even when two cameras share a serial number.' })),
      h('div', { class: 'form' },
        h('label', { class: 'f' }, 'Name', nameIn),
        h('label', { class: 'f' }, 'Source', srcIn),
        h('div', { class: 'two' }, h('label', { class: 'f' }, 'Resolution', resSel), h('label', { class: 'f' }, 'Frame rate', fpsSel)),
        custom,
        h('div', { class: 'f', style: 'display:flex;flex-direction:column;gap:6px;font-size:.75rem;font-weight:600;color:var(--text-2)' }, 'Pixel format', fmtSeg),
        h('div', { class: 'f', style: 'display:flex;flex-direction:column;gap:6px;font-size:.75rem;font-weight:600;color:var(--text-2)' }, 'Rotation', rotSeg),
        h('div', { class: 'f', style: 'display:flex;flex-direction:column;gap:6px;font-size:.75rem;font-weight:600;color:var(--text-2)' }, 'Anti-flicker',
          flickSeg, h('span', { class: 'hint', text: 'Match your mains frequency (50 Hz in India and Europe, 60 Hz in the Americas) to stop lights flickering or banding in the image.' })),
        h('label', { class: 'inline-opt' }, 'Mirror horizontally', h('span', { class: 'switch' }, mirror, h('span'))),
        err),
    ],
    footer: [remove, h('span', { class: 'spacer' }), cancel, submit],
  });
  requestAnimationFrame(() => {
    fmtCtl = segmented(fmtSeg, { value: spec.fourcc || 'MJPG' });
    rotCtl = segmented(rotSeg, { value: String(spec.rotate || 0) });
    flickCtl = segmented(flickSeg, { value: spec.anti_flicker || null });
  });
  discover();
  cancel.onclick = () => s.close();
  if (remove) {
    let armed = false;
    remove.onclick = () => {
      if (!armed) { armed = true; remove.textContent = 'Confirm remove'; setTimeout(() => { armed = false; remove.textContent = 'Remove camera'; }, 3000); return; }
      act(remove, async () => { await api('DELETE', `/api/cameras/${existing.id}`); s.close(); }, `Removed ${existing.name}.`);
    };
  }
  submit.onclick = () => {
    err.textContent = '';
    const [w, hh] = resSel.value === 'custom' ? [Number(wIn.value), Number(hIn.value)] : resSel.value.split('x').map(Number);
    const body = {
      name: nameIn.value.trim(), source: srcIn.value.trim(), width: w, height: hh, fps: Number(fpsSel.value),
      fourcc: fmtCtl?.value || 'MJPG', rotate: Number(rotCtl?.value || 0), mirror: mirror.checked, enabled: editing ? existing.enabled : true,
      anti_flicker: flickCtl?.value || spec.anti_flicker || undefined,
    };
    if (!body.name) { err.textContent = 'Give the camera a name.'; nameIn.focus(); return; }
    if (!body.source) { err.textContent = 'Pick a detected camera or enter a source.'; srcIn.focus(); return; }
    act(submit, async () => {
      try {
        if (editing) await api('PUT', `/api/cameras/${existing.id}`, body);
        else await api('POST', '/api/cameras', body);
        s.close();
        toast(editing ? 'Camera updated.' : `${body.name} added.`, 'success');
      } catch (e) { err.textContent = e.message; }
    });
  };
}

// ---------------------------------------------------------------------------
// Live model: exoskeleton (from USB frames) beside the OArm (from /joint_states)
// ---------------------------------------------------------------------------
let exoView = null, armView = null, shownTool = null;
// The left arm with the vacuum tool, as in OArm-Cumotion (beast) robot/openarm.urdf:
// link7 and the hand become plain 30 mm grey cylinders (150.1 mm + 118.15 mm),
// the hand mounted 50 mm further out, no fingers.
const ROD_GREY = [0.6, 0.6, 0.62, 1];
const VACUUM_LEFT = {
  hide: ['openarm_left_link7', 'openarm_left_hand', 'openarm_left_left_finger', 'openarm_left_right_finger'],
  add: {
    openarm_left_link7: [{ cylinder: [0.015, 0.1501], xyz: [0, 0, 0.07505], color: ROD_GREY }],
    openarm_left_hand: [{ cylinder: [0.015, 0.11815], xyz: [0, 0, 0.059075], color: ROD_GREY }],
  },
  joints: { left_openarm_hand_joint: { xyz: [0, 0, 0.1501] } },
};
let ghostOn = true;
try { ghostOn = localStorage.getItem('oarm.ghost') !== '0'; } catch { /* ignore */ }

function viewerError(host, err) {
  host.append(h('div', { class: 'viewer-error', text: `3D view unavailable: ${err?.message || err}. Check that WebGL is enabled in this browser.` }));
}

function initViewers() {
  try {
    // Facing the operator, straight on so neither arm swings into the lens (OArm uses RViz's -45°).
    exoView = new RobotViewer($('#viewExo'), 'models/exo.json', { view: [0, 16, 0.95], radius: 0.95 });
    exoView.addLabel('left_link8', 'L');
    exoView.addLabel('right_link8', 'R');
    exoView.loaded.catch((e) => viewerError($('#viewExo'), e));
  } catch (e) { viewerError($('#viewExo'), e); }
  try {
    // Shoulders sit ~0.7 m up; ~0.75 m of reach around them keeps raised arms in view.
    armView = new RobotViewer($('#viewArm'), 'models/openarm.json', { view: [-45, 19, 1.0], radius: 0.78, center: [0, 0, 0.66], ghost: true });
    armView.addLabel('openarm_left_hand', 'L');
    armView.addLabel('openarm_right_hand', 'R');
    armView.loaded.then(() => armView.showGhost(ghostOn)).catch((e) => viewerError($('#viewArm'), e));
  } catch (e) { viewerError($('#viewArm'), e); }
}

const ghostBtn = $('#btnGhost');
ghostBtn.setAttribute('aria-pressed', String(ghostOn));
ghostBtn.addEventListener('click', () => {
  ghostOn = !ghostOn;
  ghostBtn.setAttribute('aria-pressed', String(ghostOn));
  try { localStorage.setItem('oarm.ghost', ghostOn ? '1' : '0'); } catch { /* ignore */ }
  armView?.showGhost(ghostOn);
});
$('#btnResetViews').addEventListener('click', () => { exoView?.resetView(); armView?.resetView(); });

// Joint-angle readout on the exoskeleton view (what the HMI shows as numbers).
const angleCells = { left: [], right: [] };
(function buildAngles() {
  const host = $('#exoAngles');
  host.append(h('span', { class: 'h' }), h('span', { class: 'h v', text: 'Left' }), h('span', { class: 'h v', text: 'Right' }));
  for (let i = 0; i < 7; i++) {
    const l = h('span', { class: 'v', text: '—' }), r = h('span', { class: 'v', text: '—' });
    host.append(h('span', { class: 'h', text: `J${i + 1}` }), l, r);
    angleCells.left.push(l); angleCells.right.push(r);
  }
}());

function renderModels() {
  const e = S.exo, r = S.robot;
  const f = e.frame;

  // Exoskeleton
  const exoLive = !!f;
  $('#viewExo').classList.toggle('idle', !exoLive);
  $('#exoViewEmpty').hidden = exoLive;
  $('#exoViewEmpty').textContent = e.usb.status === 'disconnected' ? 'Exoskeleton not connected'
    : e.usb.status === 'error' ? 'Exoskeleton error — see the Exoskeleton card' : 'Waiting for exoskeleton data';
  $('#exoViewDot').className = `dot ${exoLive ? (e.forwarding ? 'live' : 'ok') : ''}`;
  $('#exoViewMeta').textContent = exoLive ? (e.forwarding ? `Live · ${fmtHz(e.rx_hz)}` : fmtHz(e.rx_hz)) : '';
  for (const side of ['left', 'right']) {
    const js = f?.[side]?.joints;
    angleCells[side].forEach((c, i) => { const t = js ? deg(js[i]) : '—'; if (c.textContent !== t) c.textContent = t; });
  }
  if (exoView && f) {
    const vals = {};
    for (const side of ['left', 'right']) f[side].joints.forEach((q, i) => { vals[`${side}_arm_joint_${i + 1}`] = q; });
    exoView.setJoints(vals);
  }

  // OArm
  const tool = S.tool?.left || 'gripper';
  if (armView && tool !== shownTool) { armView.setVariant(tool === 'vacuum' ? VACUUM_LEFT : null); shownTool = tool; }
  const armLive = r.available && r.streaming;
  $('#viewArm').classList.toggle('idle', !armLive);
  $('#armViewEmpty').hidden = armLive;
  $('#armViewEmpty').textContent = !r.available ? 'ROS 2 not available' : 'No /joint_states — start the pipeline';
  $('#armViewDot').className = `dot ${armLive ? 'ok' : ''}`;
  $('#armViewMeta').textContent = armLive ? fmtHz(r.js_hz) : '';
  if (armView && armLive) {
    const vals = {}, ghost = {};
    let anyCmd = false;
    for (const side of ['left', 'right']) {
      const a = r.arms[side];
      a.pos.forEach((q, i) => { if (q != null) vals[`openarm_${side}_joint${i + 1}`] = q; });
      if (a.grip != null) vals[`openarm_${side}_finger_joint1`] = a.grip;
      // Target arm = commanded joints; a side without commands sits on its measured pose.
      const src = a.cmd || a.pos;
      if (a.cmd) anyCmd = true;
      src.forEach((q, i) => { if (q != null) ghost[`openarm_${side}_joint${i + 1}`] = q; });
      if (a.grip != null) ghost[`openarm_${side}_finger_joint1`] = a.grip;
    }
    armView.setJoints(vals);
    armView.setGhost(anyCmd ? ghost : null);
  }
}

// ---------------------------------------------------------------------------
// Boot
// ---------------------------------------------------------------------------
let booted = false;
function initFromConfig() {
  if (!CFG) return;
  segMode.set(CFG.launch?.mode || 'sim', false);
  if (CFG.launch) buildOptions();        // again on every hello: the robot PC's settings may arrive later
  if (!booted) {
    loadPorts();
    booted = true;
  }
}

initViewers();
connect();

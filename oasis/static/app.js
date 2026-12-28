const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
const el = (t, a = {}, ...kids) => { const e = document.createElement(t); for (const k in a) k in e ? e[k] = a[k] : e.setAttribute(k, a[k]); e.append(...kids); return e; };
let S = null, hours = 24, draft = null, chat = [], tz = 'Europe/Zurich';
const clock = ts => new Date(ts * 1000).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', timeZone: tz });
const clone = o => JSON.parse(JSON.stringify(o));

async function api(path, body, method) {
  const r = await fetch('/api/' + path, body === undefined && !method ? {} : { method: method || 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body ?? {}) });
  if (r.status === 401 && path !== 'login') { await signedOut(); throw new Error('Sign in first'); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'That did not work');
  return d;
}
function toast(t) { $('#toast').textContent = t; $('#toast').hidden = !t; if (t) scrollTo(0, 0); }
async function act(btn, fn) {
  toast(''); btn.disabled = true;
  try { await fn(); await load(); } catch (e) { toast(e.message); } finally { btn.disabled = false; }
}
function show(ok) { $('#app').hidden = $('#nav').hidden = !ok; $('#login').hidden = $('#setup').hidden = true; }
async function signedOut() {
  const { setup, can_store } = await fetch('/api/hello').then(r => r.json());
  show(false); $(setup ? '#setup' : '#login').hidden = false; $('#noStore').hidden = can_store;
}

async function load() {
  S = await api('state?hours=' + hours); tz = S.tz; show(true);
  now(); drawChart(); reach(); log(); proposal();
  if (!draft) rulesForm();
  outdoor();
  $('#noKey').hidden = S.chat; $('#vesyncBox').hidden = S.demo; $('#ask').hidden = $('#ideas').hidden = !S.chat;
}

function now() {
  const s = S.status, d = s.decision || {};
  const rest = s.controlling && s.off_until && d.phase === 'off_hours' && !s.override;
  $('#period').textContent = (rest ? 'Off hours' : s.period) + (S.demo ? ' (demo)' : '');
  $('#next').textContent = rest ? `On from ${clock(s.off_until)}` : `${s.next_period} from ${clock(s.next_at)}`;
  $('#rh').replaceChildren(s.humidity == null ? '–' : String(Math.round(s.humidity)), el('small', {}, '%'));
  const set = s.paused ? 'paused at its own target' : s.setting || 'waiting';
  $('#setting').textContent = set[0].toUpperCase() + set.slice(1);
  const goal = Math.round(d.goal ?? s.target);
  $('#goal').textContent = rest ? 'Nothing runs now' : goal === s.target ? `Target ${s.target}%` : `Aiming for ${goal}%, target ${s.target}%`;
  const left = t => Math.max(1, Math.round((t - Date.now() / 1000) / 60)) + ' min left';
  $('#why').textContent = !s.controlling ? '' : s.override
    ? `${s.override.by === 'device' ? 'Changed on the device or in VeSync' : 'Set manually'}, ${left(s.override.until)}.`
    : d.reason ? d.reason[0].toUpperCase() + d.reason.slice(1) + '.' : '';
  const a = s.tank_empty ? 'The tank is empty.' : s.tank_lifted ? 'The tank is lifted.' : s.error;
  $('#alert').textContent = a || ''; $('#alert').hidden = !a;
  $('#watch').hidden = s.controlling; $('#acts').hidden = !s.controlling;
  const boosting = s.boost_until > Date.now() / 1000;
  $('#boost').textContent = boosting ? 'Stop boost' : `Boost ${S.rules.boost.minutes} min`;
  $('#boost').dataset.do = boosting ? 'stop_boost' : 'boost';
  $('#bed').hidden = !s.bed_early;
  $('#bed').textContent = s.bed_early === 'undo' ? 'Undo early night' : 'Going to bed early';
  $('#bed').dataset.do = s.bed_early === 'undo' ? 'undo_early' : 'bed_early';
  $('#manualBtn').textContent = s.override ? 'Back to automatic' : 'Set manually';
}

const wet = w => `${w.temp.toFixed(1).replace('-', '−')} °C, ${w.moisture.toFixed(1)} g/m³ of water`;
function outdoor() {
  const w = S.weather, n = w.now;
  $('#outdoor').hidden = !n;
  if (n) $('#outdoor').textContent = `Outside: ${wet(n)}. Warmed to 21 °C, that air would be at about ${n.at_21}% humidity.`;
  $('#placeNow').textContent = w.place ? `Now using ${w.place}.${w.error ? ` ${w.error}, trying again in a few minutes.` : ''}` : 'Off.';
  $('#noWeather').hidden = !w.place;
}

function drawChart() {
  const H = S.history, box = $('#chart'); box.replaceChildren(); $('#tip').textContent = '';
  if (H.length < 2) { box.append(el('p', { className: 'dim' }, 'The first readings appear in a few minutes.')); return; }
  const W = Math.max(300, box.clientWidth), top = 8, h = 170, gap = 22, h2 = 46, L = 30, R = 6;
  const t1 = Date.now() / 1000, t0 = Math.max(t1 - hours * 3600, H[0].ts);
  const vals = H.flatMap(p => [p.rh, p.goal ?? p.rh]);
  const lo = Math.floor(Math.min(...vals) / 5) * 5 - (Math.min(...vals) % 5 ? 0 : 5), hi = Math.ceil(Math.max(...vals) / 5) * 5 + (Math.max(...vals) % 5 ? 0 : 5);
  const x = t => L + (t - t0) / (t1 - t0) * (W - L - R), y = v => top + (hi - v) / (hi - lo) * h;
  const base = top + h + gap + h2, wait = 900 + hours * 40;
  let g = '';
  for (let v = lo; v <= hi; v += (hi - lo > 20 ? 10 : 5)) g += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="#273746"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${v}</text>`;
  const seg = f => { let d = '', pen = false, prev = 0; for (const p of H) { const v = f(p); if (v == null || p.ts < t0) { pen = false; continue; } d += (pen && p.ts - prev < wait ? 'L' : 'M') + x(p.ts).toFixed(1) + ' ' + y(v).toFixed(1); pen = true; prev = p.ts; } return d; };
  const out = p => p.mist ? 300 * p.mist / 9 * (1 + (550 / 300 - 1) * p.warm / 3) : 0;
  for (let i = 1; i < H.length; i++) {
    const p = H[i], q = H[i - 1]; if (!p.mist || p.ts - q.ts > wait) continue;
    const bh = out(p) / 550 * h2, a = x(Math.max(q.ts, t0)), w = Math.max(.6, x(p.ts) - a + .3);
    g += `<rect x="${a.toFixed(1)}" y="${(base - bh).toFixed(1)}" width="${w.toFixed(1)}" height="${bh.toFixed(1)}" fill="${p.warm ? '#d95926' : '#3987e5'}"/>`;
  }
  g += `<line x1="${L}" x2="${W - R}" y1="${base}" y2="${base}" stroke="#273746"/>`;
  g += `<path d="${seg(p => p.goal)}" fill="none" stroke="#9fb0bd" stroke-width="1.5" stroke-dasharray="4 4"/><path d="${seg(p => p.rh)}" fill="none" stroke="#eaf0f4" stroke-width="2" stroke-linejoin="round"/>`;
  // Outside, each on its own scale: one line per strip, on the same time axis.
  const O = S.weather.history.filter(p => p.ts >= t0), strips = O.length > 1 ? [['temp', 'Outside, °C'], ['moisture', 'Water in outside air, g/m³']] : [];
  let end = base;
  for (const [k, name] of strips) {
    const a = end + 34, b = a + 40, v = O.map(p => p[k]), mid = (Math.min(...v) + Math.max(...v)) / 2, half = Math.max(1, (Math.max(...v) - Math.min(...v)) / 2);
    const Y = q => b - (q - mid + half) / (2 * half) * (b - a);
    let d = '', prev = 0;
    for (const p of O) { d += (p.ts - prev < 7200 ? 'L' : 'M') + x(p.ts).toFixed(1) + ' ' + Y(p[k]).toFixed(1); prev = p.ts; }
    g += `<text x="${L}" y="${a - 10}">${name}</text>` + [mid + half, mid - half].map(q => `<line x1="${L}" x2="${W - R}" y1="${Y(q)}" y2="${Y(q)}" stroke="#273746"/><text x="${L - 6}" y="${Y(q) + 4}" text-anchor="end">${q.toFixed(1).replace('-', '−')}</text>`).join('')
      + `<path d="${d}" fill="none" stroke="#9fb0bd" stroke-width="2" stroke-linejoin="round"/>`;
    end = b;
  }
  const n = 4; for (let i = 0; i <= n; i++) {
    const t = t0 + (t1 - t0) * i / n;
    const lab = hours > 24 && t1 - t0 > 172800 ? new Date(t * 1000).toLocaleDateString('en-GB', { weekday: 'short', timeZone: tz }) : clock(t);
    g += `<text x="${x(t)}" y="${end + 16}" text-anchor="${i === 0 ? 'start' : i === n ? 'end' : 'middle'}">${lab}</text>`;
  }
  g += `<line id="cx" y1="${top}" y2="${end}" stroke="#eaf0f4" stroke-opacity=".5" visibility="hidden"/>`;
  box.innerHTML = `<svg viewBox="0 0 ${W} ${end + 20}" height="${end + 20}" role="img" aria-label="Humidity over time with mist and heating below${strips.length ? ', then outdoor temperature and moisture' : ''}">${g}</svg>
  <div class="key"><span><i style="background:#eaf0f4"></i>Humidity %</span><span><i style="background:#9fb0bd"></i>Goal</span><span><i style="background:#3987e5"></i>Mist</span><span><i style="background:#d95926"></i>With heating</span></div>`;
  const svg = box.firstChild, cx = svg.querySelector('#cx');
  const move = e => {
    const b = svg.getBoundingClientRect(), t = t0 + ((e.clientX - b.left) / b.width * W - L) / (W - L - R) * (t1 - t0);
    const p = H.reduce((a, c) => Math.abs(c.ts - t) < Math.abs(a.ts - t) ? c : a);
    cx.setAttribute('x1', x(p.ts)); cx.setAttribute('x2', x(p.ts)); cx.setAttribute('visibility', 'visible');
    const o = O.length ? O.reduce((a, c) => Math.abs(c.ts - p.ts) < Math.abs(a.ts - p.ts) ? c : a) : null;
    $('#tip').textContent = `${clock(p.ts)}: ${Math.round(p.rh)}%, ${p.mist ? 'mist ' + p.mist + (p.warm ? ' + heat ' + p.warm : '') : 'off'}${p.goal ? ', goal ' + Math.round(p.goal) + '%' : ''}${o && Math.abs(o.ts - p.ts) < 7200 ? '. Outside ' + wet(o) : ''}`;
  };
  svg.onpointermove = svg.onpointerdown = move;
}

function reach() {
  const r = S.reach, by = (m, w) => { const v = r.settings.find(s => s.mist === m && s.warm === w).settles_at; return v < 15 ? 'under 15%' : v > 80 ? 'over 80%' : Math.round(v) + '%'; };
  $('#reachNote').textContent = r.confidence === 'low'
    ? `Rough guess so far, from ${r.hours_learned} hours of data. It gets better as different settings run.`
    : `Where humidity would level off at each setting, as the room is now. Learned from ${Math.round(r.hours_learned)} hours.`;
  $('#reach').replaceChildren(el('tr', {}, el('th', {}, 'Mist'), el('th', {}, 'No heat'), el('th', {}, 'Heat 1'), el('th', {}, 'Heat 2'), el('th', {}, 'Heat 3')),
    ...[1, 3, 5, 7, 9].map(m => el('tr', {}, el('td', {}, String(m)), ...[0, 1, 2, 3].map(w => el('td', {}, by(m, w))))));
}
function log() {
  $('#log').replaceChildren(...S.events.slice(0, 20).map(e => el('li', {}, el('time', {}, clock(e.ts)), el('span', {}, e.text))));
}

// --- rules
const NAMES = { target: 'Target', floor: 'Lowest acceptable', max_mist: 'Most mist', max_warm: 'Most heating', emergency_warm: 'Heating below lowest', heat_minutes: 'Heating budget', recover_minutes: 'Time to catch up', boost: 'Boost on sudden drops', if_unattainable: "If target can't be reached", quiet_weight: 'Quiet matters (comfort mode)', display_off: 'Display off', tank_light: 'Glow when the tank is empty', start: 'Starts', stop: 'Stops', hours: 'Running hours', enabled: 'On' };
const OPTS = { boost: { off: 'Never', cool: 'Without heating', full: 'With heating' }, if_unattainable: { best_effort: 'Best it can do', quiet_floor: 'Stay quiet' }, tank_light: { off: 'Never', not_dark: 'Not at night', always: 'Always' } };
function diff(a, b, path = '') {
  const out = [];
  for (const k of new Set([...Object.keys(a || {}), ...Object.keys(b || {})])) {
    const x = a?.[k], y = b?.[k], n = path + (NAMES[k] || k.replaceAll('_', ' '));
    if (JSON.stringify(x) === JSON.stringify(y)) continue;
    if (k === 'periods') { const m = l => Object.fromEntries(l.map(p => [p.name, p])); const X = m(x), Y = m(y); for (const q of new Set([...Object.keys(X), ...Object.keys(Y)])) !Y[q] ? out.push(`${q}: removed`) : !X[q] ? out.push(`${q}: new period`) : out.push(...diff(X[q], Y[q], q + ': ')); }
    else if (x && y && typeof y === 'object') out.push(...diff(x, y, n + ': '));
    else { const f = v => v == null ? 'none' : v === true ? 'yes' : v === false ? 'no' : OPTS[k]?.[v] || v; out.push(`${n}: ${f(x)} → ${f(y)}`); }
  }
  return out;
}
function proposal() {
  const p = S.proposal; $('#proposal').hidden = !p; if (!p) return;
  $('#pwhy').textContent = p.note;
  $('#pdiff').replaceChildren(...diff({ ...S.rules, limits: 0 }, { ...p.rules, limits: 0 }).map(t => el('div', {}, t)));
}
const field = (name, help, input) => { const s = el('span', {}, name); if (help) s.append(el('small', {}, help)); return el('div', { className: 'f' }, s, input); };
function step(o, k, min, max, fmt = v => v, by = 1, nul) {
  const out = el('output', {}), put = () => { out.textContent = o[k] == null ? nul : fmt(o[k]); };
  const go = d => { o[k] = o[k] == null ? (d < 0 ? max : null) : d > 0 && nul && o[k] >= max ? null : Math.min(max, Math.max(min, o[k] + d * by)); put(); dirty(); };
  put();
  return el('div', { className: 'step' }, el('button', { type: 'button', onclick: () => go(-1), 'aria-label': 'Less' }, '−'), out, el('button', { type: 'button', onclick: () => go(1), 'aria-label': 'More' }, '+'));
}
const choose = (o, k, opts) => { const s = el('select', { onchange: e => { o[k] = e.target.value; dirty(); }, 'aria-label': NAMES[k] || k }, ...Object.entries(opts).map(([v, t]) => el('option', { value: v }, t))); s.value = o[k]; return s; };
const check = (o, k, l) => el('input', { type: 'checkbox', checked: o[k], 'aria-label': l, onchange: e => { o[k] = e.target.checked; dirty(); } });
const pc = v => v + '%', mn = v => v + ' min', off = v => v || 'Off';
function dirty() { $('#save').hidden = false; $('#tried').replaceChildren(); }

function rulesForm(keep) {
  if (!keep) draft = clone(S.rules);
  const d = draft, box = $('#rules'); box.replaceChildren();
  const seg = el('div', { className: 'seg', style: 'margin:14px 0 8px' }, ...[['target', 'Target'], ['comfort', 'Comfort']].map(([v, t]) => el('button', { type: 'button', 'aria-pressed': d.mode === v, onclick: () => { d.mode = v; rulesForm(1); dirty(); } }, t)));
  box.append(seg, el('p', { className: 'small dim' }, d.mode === 'comfort'
    ? 'No fixed target. It balances humidity against noise, and Claude checks in twice a day to improve the balance, if a key is set.'
    : 'Reaches and holds the target with the quietest setting that works.'));
  const u = d.hours, time = (k, l) => el('input', { type: 'time', value: u[k], 'aria-label': l, onchange: e => { u[k] = e.target.value; dirty(); } });
  box.append(el('h2', {}, 'Running hours'), el('div', { className: 'card' }, field('Only run at set hours', 'Switched off the rest of the day', check(u, 'enabled', 'Only run at set hours')),
    field('On from', '', time('start', 'On from')), field('Off from', '', time('stop', 'Off from'))), el('h2', {}, 'Periods'));
  for (const p of d.periods) {
    const more = el('details', {}, el('summary', {}, 'More'),
      field('Time to catch up', 'Longer is quieter', step(p, 'recover_minutes', 15, 360, mn, 15)),
      field('Boost on sudden drops', '', choose(p, 'boost', OPTS.boost)),
      field("If target can't be reached", '', choose(p, 'if_unattainable', OPTS.if_unattainable)),
      field('Heating below lowest', 'Only as a last resort', step(p, 'emergency_warm', 0, 3, off)),
      field('Heating budget', 'Per period', step(p, 'heat_minutes', 0, 480, mn, 15, 'No limit')),
      field('Quiet matters', 'Comfort mode only', step(p, 'quiet_weight', 1, 10, v => v + '×')));
    if (d.periods.length > 1) more.append(el('button', { type: 'button', onclick: () => { d.periods.splice(d.periods.indexOf(p), 1); rulesForm(1); dirty(); } }, `Remove ${p.name}`));
    box.append(el('div', { className: 'card' },
      el('div', { className: 'f' }, el('input', { type: 'text', value: p.name, maxLength: 30, 'aria-label': 'Period name', oninput: e => { p.name = e.target.value; dirty(); } }), el('input', { type: 'time', value: p.start, 'aria-label': 'Starts at', onchange: e => { p.start = e.target.value; dirty(); } })),
      field('Target', '', step(p, 'target', 35, 60, pc)), field('Lowest acceptable', '', step(p, 'floor', 30, 60, pc)),
      field('Most mist', '', step(p, 'max_mist', 1, 9)), field('Most heating', 'The noisy part', step(p, 'max_warm', 0, 3, off)), field('Display off', "The humidifier's own display", check(p, 'display_off', 'Display off')), more));
  }
  if (d.periods.length < 8) box.append(el('button', { type: 'button', style: 'margin-top:12px', onclick: () => { d.periods.push({ ...clone(d.periods.at(-1)), name: 'New', start: '15:00' }); rulesForm(1); dirty(); } }, 'Add a period'));
  const b = d.boost, r = d.prep, l = d.limits;
  box.append(el('h2', {}, 'Sudden drops'), el('div', { className: 'card' }, field('Boost automatically', '', check(b, 'enabled', 'Boost automatically')),
    field('When it falls by', '', step(b, 'drop_per_hour', 1, 15, v => v + '%/h')), field('Boost for', '', step(b, 'minutes', 5, 120, mn, 5)), field('Most heating', '', step(b, 'max_warm', 0, 3, off)), field('Pause between boosts', '', step(b, 'cooldown_minutes', 0, 360, mn, 15))),
    el('h2', {}, 'Before a quieter period'), el('div', { className: 'card' }, field('Fill up first', '', check(r, 'enabled', 'Fill up first')), field('Start', '', step(r, 'minutes', 15, 240, v => v + ' min before', 15)), field('Go above its target by', '', step(r, 'extra', 0, 8, pc))),
    el('h2', {}, 'Night light'), el('div', { className: 'card' }, field('Glow when the tank is empty', 'Red. "Not at night" means not while the display is off', choose(d, 'tank_light', OPTS.tank_light))),
    el('h2', {}, 'Your limits'), el('p', { className: 'small dim' }, 'Claude can never change these.'), el('div', { className: 'card' }, field('Never above', 'Switches off', step(l, 'max_humidity', 40, 65, pc)), field('Heating, at most', 'Always', step(l, 'max_warm', 0, 3, off)), field('Claude may change rules', 'Without asking you', check(l, 'claude_can_apply', 'Claude may change rules'))),
    el('div', { className: 'row' }, el('button', { type: 'button', hidden: !S.status.controlling, onclick: e => act(e.target, () => api('do/hand_back', {})) }, 'Hand back to the built-in auto')));
}
$('#undo').onclick = () => { rulesForm(); $('#save').hidden = true; };
$('#apply').onclick = e => act(e.target, async () => { await api('rules', draft, 'PUT'); draft = null; $('#save').hidden = true; });
$('#try').onclick = async e => {
  toast(''); e.target.disabled = true;
  try {
    const t = await api('try', draft), row = (n, k, u = '') => el('tr', {}, el('td', {}, n), el('td', {}, t.now[k] + u), el('td', {}, t.new[k] + u));
    $('#tried').replaceChildren(el('table', {}, el('tr', {}, el('th', {}, 'Next 24 h, simulated'), el('th', {}, 'Now'), el('th', {}, 'New')), row('Average', 'average_humidity', '%'), row('Below lowest', 'minutes_below_floor', ' min'), row('Heating', 'heating_minutes', ' min'), row('Noise score', 'average_noise_score')),
      t.new.model_confidence === 'low' ? el('p', { className: 'small dim' }, 'Still a rough guess: it has not seen much of your room yet.') : '');
  } catch (x) { toast(x.message); } finally { e.target.disabled = false; }
};

// --- actions
document.addEventListener('click', e => {
  const b = e.target.closest('button'); if (!b) return;
  if (b.dataset.do) act(b, () => api('do/' + b.dataset.do, {}));
  if (b.dataset.answer) act(b, async () => { await api(`proposal/${S.proposal.id}/${b.dataset.answer}`, {}); draft = null; $('#save').hidden = true; });
  if (b.dataset.h) { hours = +b.dataset.h; $$('#range button').forEach(x => x.setAttribute('aria-pressed', x === b)); load().catch(x => toast(x.message)); }
  if (b.dataset.v) { $$('nav button').forEach(x => x === b ? x.setAttribute('aria-current', 'page') : x.removeAttribute('aria-current')); for (const v of ['now', 'rules', 'claude']) $('#v-' + v).hidden = v !== b.dataset.v; scrollTo(0, 0); if (b.dataset.v === 'now' && S) drawChart(); }
});
$('#manualBtn').onclick = e => {
  if (S.status.override) return act(e.target, () => api('do/resume', {}));
  const m = { mist: S.status.mist || 3, warm: S.status.warm || 0, minutes: 60 }, f = $('#manual'); f.hidden = !f.hidden;
  f.replaceChildren(field('Mist', '', step(m, 'mist', 0, 9, off)), field('Heating', '', step(m, 'warm', 0, S.rules.limits.max_warm, off)), field('For', '', step(m, 'minutes', 15, 720, mn, 15)), el('div', { className: 'row' }, el('button', { className: 'main' }, 'Set')));
  f.onclick = () => { if (!draftChanged()) $('#save').hidden = true; };
  f.onsubmit = x => { x.preventDefault(); act(x.submitter, async () => { await api('manual', m); f.hidden = true; }); };
};
const draftChanged = () => draft && JSON.stringify(draft) !== JSON.stringify(S.rules);
$('#login').onsubmit = async e => { e.preventDefault(); $('#loginErr').textContent = ''; try { await api('login', { password: $('#pw').value }); $('#pw').value = ''; await load(); } catch (x) { $('#loginErr').textContent = x.message; } };

const loginForm = (id, path, done) => $(id).onsubmit = async e => {
  e.preventDefault();
  const f = e.target, b = f.querySelector('button'), msg = f.querySelector('[role=alert]'), t = b.textContent;
  msg.textContent = ''; b.disabled = true; b.textContent = 'Checking with VeSync…';
  try { await api(path, Object.fromEntries(new FormData(f))); f.reset(); done(); await load(); }
  catch (x) { msg.textContent = x.message; } finally { b.disabled = false; b.textContent = t; }
};
const setPlace = (btn, body) => act(btn, () => api('weather', body));
$('#weather').onsubmit = e => { e.preventDefault(); const f = e.target; setPlace(e.submitter, Object.fromEntries(new FormData(f))).then(() => { if ($('#toast').hidden) f.place.value = ''; }); };
$('#noWeather').onclick = e => setPlace(e.target, { place: '' });
loginForm('#setup', 'setup', () => {});
loginForm('#vesync', 'vesync', () => { $('#vesyncBox').open = false; toast('VeSync login saved.'); });

// --- chat
const bubble = (r, t) => { const m = el('div', { className: 'msg ' + r }, t); $('#msgs').append(m); m.scrollIntoView({ block: 'nearest' }); return m; };
async function send(t) {
  $('#ideas').replaceChildren(); chat.push({ role: 'user', content: t }); bubble('user', t);
  const w = bubble('assistant dim', 'Looking at your humidifier…'), b = $('#ask button'); b.disabled = true;
  try { const r = await api('chat', { messages: chat.slice(-39 + (chat.length + 1) % 2) }); chat.push({ role: 'assistant', content: (r.text || '…').slice(0, 4000) }); w.textContent = r.text || '…'; w.classList.remove('dim'); load(); }
  catch (e) { chat.pop(); w.textContent = e.message; } finally { b.disabled = false; }
}
$('#ask').onsubmit = e => { e.preventDefault(); const t = $('#q').value.trim(); if (t) { $('#q').value = ''; send(t); } };
$('#ideas').append(...['How was last night?', 'Make nights quieter', 'Is my target realistic?'].map(t => el('button', { type: 'button', onclick: () => send(t) }, t)));

load().catch(e => { if (e.message !== 'Sign in first') { show(true); toast(e.message); } });
setInterval(() => { if (!document.hidden && !$('#app').hidden) load().catch(() => {}); }, 30000);
document.addEventListener('visibilitychange', () => { if (!document.hidden && S) load().catch(() => {}); });

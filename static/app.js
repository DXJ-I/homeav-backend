'use strict';
/* HomeAV web — mirrors the native app: Watch, Listen, Requests, Settings. No build step, no dependencies. */
const $ = (s, r = document) => r.querySelector(s);

// ---------------------------------------------------------------- helpers
const ICONS = {
  watch: '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="m10.5 9.5 4 2.5-4 2.5z" fill="currentColor"/>',
  listen: '<path d="M9 18V6l10-2v12"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/>',
  requests: '<circle cx="12" cy="12" r="9"/><path d="M12 8v8M8 12h8"/>',
  settings: '<path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  back: '<path d="m15 5-7 7 7 7"/>',
  play: '<path d="M7 4.5v15l13-7.5z" fill="currentColor"/>',
  pause: '<path d="M7 5h3.5v14H7zM13.5 5H17v14h-3.5z" fill="currentColor"/>',
  next: '<path d="M6 5v14l9-7zM17 5h2.5v14H17z" fill="currentColor"/>',
  prev: '<path d="M18 5v14l-9-7zM4.5 5H7v14H4.5z" fill="currentColor"/>',
  close: '<path d="M6 6l12 12M18 6 6 18"/>',
  captions: '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M8 11.5h2.5M8 15h2.5M13.5 11.5H16M13.5 15H16"/>',
  heart: '<path d="M12 20s-7-4.4-7-10a4 4 0 0 1 7-2.6A4 4 0 0 1 19 10c0 5.6-7 10-7 10z"/>',
  download: '<path d="M12 4v11m0 0-4-4m4 4 4-4M5 20h14"/>',
  logout: '<path d="M14 4h4a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-4M10 16l-4-4 4-4M6 12h10"/>',
  film: '<rect x="4" y="4" width="16" height="16" rx="3"/><path d="M8 4v16M16 4v16M4 9h4M16 9h4M4 15h4M16 15h4"/>',
  note: '<path d="M9 18V6l10-2v12"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/>',
  mic: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/>',
  wifi: '<path d="M5 12a10 10 0 0 1 14 0M8.5 15.5a5 5 0 0 1 7 0"/><circle cx="12" cy="19" r="1" fill="currentColor"/>',
};
function icon(name) {
  const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  s.setAttribute('viewBox', '0 0 24 24'); s.setAttribute('fill', 'none'); s.setAttribute('stroke', 'currentColor');
  s.setAttribute('stroke-width', '1.8'); s.setAttribute('stroke-linecap', 'round'); s.setAttribute('stroke-linejoin', 'round');
  s.setAttribute('aria-hidden', 'true'); s.innerHTML = ICONS[name] || ''; return s;
}
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat(Infinity)) { if (kid == null || kid === false) continue; el.append(kid.nodeType ? kid : document.createTextNode(String(kid))); }
  return el;
}
const store = {
  get(key, fallback) { try { const v = localStorage.getItem(key); return v == null ? fallback : JSON.parse(v); } catch { return fallback; } },
  set(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage full or blocked */ } },
  del(key) { try { localStorage.removeItem(key); } catch { /* ignore */ } },
};
const fmtTime = s => { s = Math.max(0, Math.floor(s || 0)); const hh = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), ss = s % 60; return (hh ? hh + ':' + String(m).padStart(2, '0') : m) + ':' + String(ss).padStart(2, '0'); };
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
function toast(message, kind = '') {
  const t = h('div', { class: 'toast ' + kind }, message); $('#toasts').append(t); setTimeout(() => t.remove(), kind === 'error' ? 7000 : 3500);
}
const errText = e => (e && e.message) || 'Something went wrong.';

// ---------------------------------------------------------------- session / API
const session = { access: localStorage.getItem('homeav_access') || '', refresh: localStorage.getItem('homeav_refresh') || '', user: null, profile: null, profiles: [], canManage: false, maxProfiles: 6 };
function saveTokens(d) {
  session.access = d.access_token; session.refresh = d.refresh_token; localStorage.setItem('homeav_access', session.access); localStorage.setItem('homeav_refresh', session.refresh);
  if (d.profile) session.profile = d.profile;
}
let refreshing = null;
function refreshTokens() {
  if (!session.refresh) return Promise.resolve(false);
  refreshing ||= fetch('/api/v1/auth/refresh', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ refresh_token: session.refresh }) })
    .then(async r => { if (!r.ok) return false; saveTokens(await r.json()); return true; }).catch(() => false).finally(() => { refreshing = null; });
  return refreshing;
}
async function authFetch(path, options = {}, retry = true) {
  const headers = { Accept: 'application/json', ...(options.body ? { 'Content-Type': 'application/json' } : {}), ...(session.access ? { Authorization: 'Bearer ' + session.access } : {}), ...(options.headers || {}) };
  let response;
  try { response = await fetch(path, { ...options, headers }); }
  catch { throw new Error('Unable to reach the HomeAV server. Check your connection and that the backend container is running.'); }
  if (response.status === 401 && retry && !path.startsWith('/api/v1/auth/') && await refreshTokens()) return authFetch(path, options, false);
  if (response.status === 401 && !path.startsWith('/api/v1/auth/')) { signOut(false); }
  return response;
}
async function api(path, options = {}) {
  const response = await authFetch(path, options);
  if (response.status === 204) return null;
  let data; try { data = await response.json(); } catch { data = { detail: response.statusText }; }
  if (!response.ok) {
    const detail = typeof data.detail === 'string' ? data.detail : 'Request failed';
    if (response.status === 404 && !/provider|found|artwork/i.test(detail)) throw new Error('The HomeAV server does not provide this endpoint. Redeploy the backend and web UI together.');
    throw new Error(detail + (response.status >= 500 && response.status !== 502 ? ` (${response.status})` : ''));
  }
  return data;
}

// ---------------------------------------------------------------- authenticated artwork (img tags cannot send Bearer headers)
const blobCache = new Map(); let inflight = 0; const waiting = [];
function pump() { while (inflight < 6 && waiting.length) waiting.shift()(); }
function loadBlob(path) {
  if (blobCache.has(path)) return blobCache.get(path);
  const p = new Promise((resolve, reject) => waiting.push(async () => {
    inflight++;
    try { const r = await authFetch(path, { headers: { Accept: 'image/*' } }); if (!r.ok) throw new Error('no image'); resolve(URL.createObjectURL(await r.blob())); }
    catch (e) { reject(e); } finally { inflight--; pump(); }
  }));
  blobCache.set(path, p); p.catch(() => setTimeout(() => blobCache.delete(path), 30000)); pump(); return p;
}
const io = 'IntersectionObserver' in window ? new IntersectionObserver(entries => {
  for (const en of entries) if (en.isIntersecting) { io.unobserve(en.target); en.target._load && en.target._load(); }
}, { rootMargin: '300px' }) : null;
function art(src, { kind = 'poster', fallback = 'film', progress = 0, remote = false } = {}) {
  const box = h('div', { class: 'art' + (kind === 'square' ? ' sq' : kind === 'round' ? ' round' : kind === 'wide' ? '' : '') }, icon(fallback));
  if (kind === 'wide') box.style.aspectRatio = '16/9';
  if (src) {
    box._load = () => {
      const p = remote ? Promise.resolve(src) : loadBlob(src);
      p.then(url => { const img = h('img', { alt: '', decoding: 'async' }); img.onload = () => { img.classList.add('in'); box.querySelector('svg')?.remove(); }; img.src = url; box.prepend(img); }).catch(() => {});
    };
    io ? io.observe(box) : box._load();
  }
  if (progress > 0) box.append(h('div', { class: 'progress' }, h('i', { style: `width:${Math.min(100, progress * 100)}%` })));
  return box;
}
const skeletons = (n, square) => Array.from({ length: n }, () => h('div', {}, h('div', { class: 'skeleton', style: `aspect-ratio:${square ? '1' : '2/3'}` }), h('div', { class: 'skeleton', style: 'height:12px;margin-top:10px;width:80%' })));
function emptyState(symbol, title, message, actionLabel, action) {
  return h('div', { class: 'empty' }, icon(symbol), h('h3', {}, title), h('p', {}, message), actionLabel ? h('button', { class: 'btn secondary', onclick: action }, actionLabel) : null);
}

// ---------------------------------------------------------------- per-user data (favourites, resume, preferences)
// Per profile; the owner keeps the original keys so data saved before profiles existed stays with them.
const ukey = k => `homeav.${session.user ? session.user.username : '_'}${session.profile && !session.profile.is_owner ? '~' + session.profile.id : ''}.${k}`;
const favourites = { all: () => store.get(ukey('favs'), {}), has(id) { return id in this.all(); }, toggle(item) { const a = this.all(); if (item.id in a) delete a[item.id]; else a[item.id] = slim(item); store.set(ukey('favs'), a); return item.id in a; } };
const slim = i => ({ id: i.id, name: i.name, type: i.type, year: i.year, image_url: i.image_url, overview: i.overview, genres: i.genres, runtime_minutes: i.runtime_minutes, rating: i.rating, official_rating: i.official_rating });
const resume = { all: () => store.get(ukey('resume'), {}), get(id) { return this.all()[id]; }, set(item, pos, dur) { const a = this.all(); a[item.id] = { pos, dur, item: slim(item), at: Date.now() }; store.set(ukey('resume'), a); }, clear(id) { const a = this.all(); delete a[id]; store.set(ukey('resume'), a); } };
const LANGS = [['en', 'English', ['en', 'eng']], ['fr', 'French', ['fr', 'fre', 'fra']], ['de', 'German', ['de', 'ger', 'deu']], ['es', 'Spanish', ['es', 'spa']], ['it', 'Italian', ['it', 'ita']], ['pt', 'Portuguese', ['pt', 'por']], ['nl', 'Dutch', ['nl', 'dut', 'nld']], ['ja', 'Japanese', ['ja', 'jpn']], ['ko', 'Korean', ['ko', 'kor']], ['zh', 'Chinese', ['zh', 'chi', 'zho']], ['ar', 'Arabic', ['ar', 'ara']], ['hi', 'Hindi', ['hi', 'hin']]];
const prefs = {
  defaults: { quality: 'auto', subtitleMode: 'auto', subtitleLanguage: 'en', audioLanguage: '' },
  get() { return { ...this.defaults, ...store.get('homeav.playback', {}) }; },
  set(patch) { store.set('homeav.playback', { ...this.get(), ...patch }); },
};
const langMatch = (track, code) => !!track && !!code && (LANGS.find(l => l[0] === code)?.[2] || [code]).includes(String(track).toLowerCase());
/** Same rules as the Apple TV app: subtitles in "auto" only when the spoken language is not the preferred one. */
function initialTracks(options, p = prefs.get()) {
  const audio = p.audioLanguage ? options.audio.find(t => langMatch(t.language, p.audioLanguage))?.index ?? null : null;
  const spoken = options.audio.find(t => t.index === (audio ?? options.default_audio)) || options.audio[0];
  const cands = options.subtitles.filter(t => langMatch(t.language, p.subtitleLanguage));
  const full = cands.find(t => !t.forced && t.text_based) || cands[0];
  if (p.subtitleMode === 'off') return { audio, subtitle: null };
  if (p.subtitleMode === 'always') return { audio, subtitle: full ? full.index : null };
  if (spoken && langMatch(spoken.language, p.subtitleLanguage)) return { audio, subtitle: cands.find(t => t.forced && t.text_based)?.index ?? null };
  return { audio, subtitle: full ? full.index : null };
}

// ---------------------------------------------------------------- shell, auth, routing
const ALL_NAV = [['watch', 'Watch'], ['listen', 'Listen'], ['requests', 'Requests'], ['settings', 'Settings']];
let NAV = ALL_NAV;
let mode = 'login';
/** Destinations the active profile may use; the server refuses the hidden ones too. */
function navForProfile() {
  const p = session.profile;
  return ALL_NAV.filter(([id]) => !p || (id === 'listen' ? p.allow_music !== false : id === 'requests' ? p.allow_requests !== false : true));
}
function buildNav() {
  NAV = navForProfile();
  const link = (id, label, cls) => h('a', { href: '#/' + id, 'data-nav': id, class: cls }, icon(id), h('span', {}, label));
  $('#sideNav').replaceChildren(...NAV.map(([id, l]) => link(id, l)));
  $('#tabBar').replaceChildren(...NAV.map(([id, l]) => link(id, l)));
  $('#logout').replaceChildren(icon('logout'));
  $('#features').replaceChildren(...[['watch', 'Watch', 'Stream films and series and pick up where you left off.'], ['listen', 'Listen', 'Browse every album and artist in your music library.'], ['requests', 'Request', 'Ask for new titles and watch them arrive.']]
    .map(([i, t, d]) => h('div', {}, h('span', { class: 'ic' }, icon(i)), h('div', {}, h('b', {}, t), h('small', {}, d)))));
}
function setMode(next) {
  mode = next; const login = mode === 'login';
  $('#authTitle').textContent = login ? 'Welcome back' : 'Create your account';
  $('#authSubmit').textContent = login ? 'Sign in' : 'Create account';
  $('#authHelp').textContent = login ? 'Sign in to your HomeAV account.' : 'Username: 3–32 letters, numbers, dots, dashes or underscores. Password: at least 8 characters with a letter and a number.';
  $('#passInput').autocomplete = login ? 'current-password' : 'new-password';
  // Length rules apply only when creating an account, so existing accounts can always sign in.
  if (login) { $('#passInput').removeAttribute('minlength'); $('#userInput').removeAttribute('minlength'); }
  else { $('#passInput').setAttribute('minlength', '8'); $('#userInput').setAttribute('minlength', '3'); }
  $('#createAccountLink').textContent = login ? 'Create account' : 'Sign in instead';
}
async function loadAuthConfig() {
  try { const r = await fetch('/api/v1/auth/config', { cache: 'no-store' }); if (r.ok) { const c = await r.json(); $('#authSwitch').hidden = !c.registration_enabled; } }
  catch { /* older backends: the register endpoint stays authoritative */ }
}
$('#createAccountLink').onclick = () => setMode(mode === 'login' ? 'register' : 'login');
$('#authForm').addEventListener('submit', async e => {
  e.preventDefault(); const btn = $('#authSubmit'); btn.disabled = true; const label = btn.textContent; btn.textContent = mode === 'login' ? 'Signing in…' : 'Creating account…';
  try {
    const data = await api('/api/v1/auth/' + (mode === 'login' ? 'login' : 'register'), { method: 'POST', body: JSON.stringify({ username: $('#userInput').value.trim(), password: $('#passInput').value }) });
    saveTokens(data); $('#passInput').value = '';
    // Older backends did not return the profile with the token pair.
    await enterApp(data.user || await api('/api/v1/auth/me'), { ask: true });
  } catch (err) { toast(errText(err), 'error'); } finally { btn.disabled = false; btn.textContent = label; }
});
function showApp(user) {
  session.user = user; if (!session.profile && user.profile) session.profile = user.profile;
  $('#auth').hidden = true; $('#app').hidden = false; $('#who')?.remove();
  buildNav(); paintIdentity();
  route();
}

// ---------------------------------------------------------------- profiles ("Who's watching?")
const AVATARS = { person: '🙂', star: '⭐', heart: '❤️', bolt: '⚡', leaf: '🍃', flame: '🔥', moon: '🌙', sun: '☀️', music: '🎵', game: '🎮', rocket: '🚀', crown: '👑', sparkles: '✨', cat: '🐱', dog: '🐶', bird: '🐦', fish: '🐟', hare: '🐰', tortoise: '🐢', car: '🚗', ball: '⚽' };
const COLORS = { burgundy: ['#B0173F', '#4A0015'], rose: ['#E06A82', '#8E2A45'], coral: ['#F2786B', '#9C3327'], amber: ['#F2B441', '#9A5A08'], lime: ['#9BCB4C', '#46701A'], emerald: ['#34D399', '#0B6B4A'], teal: ['#2BB3B1', '#0B5957'], sky: ['#5AB0F0', '#1B5590'], indigo: ['#7B83EB', '#343A99'], violet: ['#B07AE8', '#572A93'], slate: ['#8C93A3', '#383D4A'] };
const MATURITY = [['little_kids', 'Little kids', 'G, U, TV-Y and TV-G'], ['older_kids', 'Older kids', 'Up to PG, TV-Y7, TV-PG and 12'], ['teens', 'Teens', 'Up to PG-13, TV-14 and 15'], ['all', 'All maturity ratings', 'Every title in the library']];
function avatarEl(p, size = 36) {
  const [a, b] = COLORS[p.color] || COLORS.burgundy;
  return h('span', { class: 'pavatar', style: `width:${size}px;height:${size}px;font-size:${Math.round(size * 0.48)}px;background:linear-gradient(135deg,${a},${b})`, 'aria-hidden': 'true' }, AVATARS[p.avatar] || AVATARS.person);
}
const roleLabel = p => p.is_owner ? 'Account owner' : p.is_kids ? 'Kids · ' + p.maturity_label : (p.max_age == null ? 'Full access' : p.maturity_label);
function paintIdentity() {
  const p = session.profile, u = session.user;
  const av = $('#avatar');
  if (p) { const el = avatarEl(p, 36); el.id = 'avatar'; el.classList.add('avatar'); av.replaceWith(el); $('#username').textContent = p.name; $('#accountLine').textContent = session.profiles.length > 1 ? roleLabel(p) : 'HomeAV account'; }
  else if (u) { av.textContent = u.username.slice(0, 1).toUpperCase(); $('#username').textContent = u.username; }
  $('#switchProfile').hidden = !(p && session.profiles.length > 1);
  $('#logout').hidden = !!(p && p.is_kids);
}
async function loadProfiles() {
  try {
    const r = await api('/api/v1/profiles');
    session.profiles = r.profiles; session.canManage = r.can_manage; session.maxProfiles = r.max_profiles;
    session.profile = r.profiles.find(x => x.id === r.active_profile_id) || session.profile;
    return r;
  } catch { session.profiles = session.profile ? [session.profile] : []; return null; } // older backends: one profile
}
async function enterApp(user, { ask = false } = {}) {
  session.user = user; if (user.profile) session.profile = user.profile;
  await loadProfiles();
  const chosen = sessionStorage.getItem('homeav.profileChosen');
  if (session.profiles.length > 1 && (ask || !chosen)) { $('#auth').hidden = true; $('#app').hidden = true; showWho({ dismissible: false }); return; }
  showApp(user);
}
async function selectProfile(p, pin) {
  const data = await api(`/api/v1/profiles/${encodeURIComponent(p.id)}/select`, { method: 'POST', body: JSON.stringify({ pin: pin || null, refresh_token: session.refresh || null }) });
  saveTokens(data); session.profile = data.profile || p; sessionStorage.setItem('homeav.profileChosen', '1');
  blobCache.clear(); musicCache = {};
  stopAudio(); closePlayer(); await loadProfiles();
}
/** PIN prompt. `attempt(pin)` returns an error message to show, or null when the PIN was accepted. */
function pinDialog(p, title, attempt) {
  return new Promise(resolve => {
    let accepted = false;
    const input = h('input', { class: 'field pin', type: 'password', inputmode: 'numeric', autocomplete: 'off', maxlength: '4', pattern: '[0-9]*', 'aria-label': 'PIN' });
    const err = h('p', { class: 'help pin-error', 'aria-live': 'assertive' });
    const form = h('form', { class: 'pin-form' }, avatarEl(p, 72), h('h2', {}, title || 'Enter your PIN'), h('p', { class: 'help' }, p.name), input, err,
      h('div', { class: 'row' }, h('button', { class: 'btn secondary', type: 'button', onclick: () => dlg.close() }, 'Cancel'), h('button', { class: 'btn primary', type: 'submit' }, 'Continue')));
    const dlg = h('dialog', { class: 'sheet' }, form);
    let busy = false;
    form.addEventListener('submit', async e => {
      e.preventDefault(); if (busy) return;
      if (!/^\d{4}$/.test(input.value)) { err.textContent = 'A PIN is four digits.'; return; }
      busy = true; const problem = await attempt(input.value); busy = false;
      if (problem) { err.textContent = problem; input.value = ''; input.focus(); return; }
      accepted = true; dlg.close();
    });
    input.addEventListener('input', () => { input.value = input.value.replace(/\D/g, '').slice(0, 4); if (input.value.length === 4) form.requestSubmit(); });
    dlg.addEventListener('close', () => { dlg.remove(); resolve(accepted); });
    document.body.append(dlg); dlg.showModal(); input.focus();
  });
}
/** Switches to a profile, asking for its PIN when it has one. Resolves true once it is active. */
async function unlockAndSelect(p, { title } = {}) {
  if (!p.has_pin || (session.profile && session.profile.id === p.id)) { await selectProfile(p); return true; }
  return pinDialog(p, title, async pin => { try { await selectProfile(p, pin); return null; } catch (e) { return errText(e); } });
}
function showWho({ dismissible = true } = {}) {
  $('#who')?.remove();
  const tiles = session.profiles.map(p => h('button', { class: 'who-tile', 'aria-label': p.name + (p.is_kids ? ', kids profile' : '') + (p.has_pin ? ', locked' : ''), onclick: async () => {
    try { if (await unlockAndSelect(p)) { $('#who')?.remove(); showApp(session.user); } } catch (e) { toast(errText(e), 'error'); }
  } }, avatarEl(p, 132), h('b', {}, p.name), p.is_kids ? h('span', { class: 'kids-badge' }, 'KIDS') : null, p.has_pin ? h('small', { class: 'help' }, '🔒 Locked') : null));
  const manage = h('button', { class: 'btn secondary', onclick: async () => {
    const owner = session.profiles.find(p => p.is_owner);
    try { if (session.profile?.is_owner || (owner && await unlockAndSelect(owner, { title: `Enter ${owner.name}'s PIN to manage profiles` }))) { $('#who')?.remove(); showApp(session.user); go('settings/profiles'); } } catch (e) { toast(errText(e), 'error'); }
  } }, 'Manage profiles');
  const cancel = dismissible ? h('button', { class: 'btn secondary', onclick: () => $('#who')?.remove() }, 'Cancel') : null;
  const view = h('div', { id: 'who', class: 'who', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'whoTitle' },
    h('img', { src: '/assets/homeav-logo.png', alt: '', width: 64, height: 64 }), h('h1', { id: 'whoTitle' }, 'Who’s watching?'), h('div', { class: 'who-grid' }, tiles), h('div', { class: 'row' }, manage, cancel));
  document.body.append(view); view.querySelector('.who-tile')?.focus();
}
function profileEditor(p) {
  const owner = session.profile?.is_owner, isNew = !p, limits = owner && !(p && p.is_owner);
  const d = p ? { ...p } : { name: '', avatar: 'person', color: 'rose', is_kids: false, maturity: 'all', allow_unrated: true, allow_music: true, allow_requests: true };
  let pin = null, removePin = false;
  const preview = h('div', { class: 'preview' });
  const paintPreview = () => preview.replaceChildren(avatarEl(d, 72));
  const name = h('input', { class: 'field', maxlength: '24', value: d.name, placeholder: 'Profile name', 'aria-label': 'Profile name', required: true });
  const swatches = (map, key, render) => h('div', { class: 'swatches', role: 'radiogroup' }, Object.keys(map).map(k => {
    const b = h('button', { type: 'button', role: 'radio', 'aria-checked': String(d[key] === k), 'aria-label': k, onclick: () => { d[key] = k; b.parentElement.querySelectorAll('button').forEach(x => x.setAttribute('aria-checked', String(x === b))); paintPreview(); } }, render(k));
    return b;
  }));
  const check = (label, key) => h('label', { class: 'setting' }, h('span', {}, label), h('input', { type: 'checkbox', checked: !!d[key], onchange: e => { d[key] = e.target.checked; } }));
  const kids = check('Kids profile', 'is_kids');
  const maturity = h('select', { class: 'field', onchange: e => { d.maturity = e.target.value; } }, MATURITY.map(([v, l, help]) => h('option', { value: v, selected: d.maturity === v, title: help }, l)));
  const pinLabel = h('span', {}, p && p.has_pin ? 'PIN set' : 'No PIN');
  const pinInput = h('input', { class: 'field pin', type: 'password', inputmode: 'numeric', maxlength: '4', placeholder: 'New 4-digit PIN', 'aria-label': 'New PIN', oninput: e => { e.target.value = e.target.value.replace(/\D/g, '').slice(0, 4); pin = e.target.value.length === 4 ? e.target.value : null; removePin = false; } });
  const dlg = h('dialog', { class: 'sheet wide' });
  const form = h('form', { method: 'dialog', class: 'editor' },
    h('h2', {}, isNew ? 'New profile' : 'Edit profile'),
    h('div', { class: 'row' }, preview, name),
    h('h4', {}, 'Avatar'), swatches(AVATARS, 'avatar', k => h('span', { class: 'emoji' }, AVATARS[k])),
    h('h4', {}, 'Colour'), swatches(COLORS, 'color', k => h('span', { class: 'dot', style: `background:linear-gradient(135deg,${COLORS[k][0]},${COLORS[k][1]})` })),
    limits ? h('div', { class: 'card limits' }, h('h4', {}, 'Content limits'), kids, h('label', { class: 'setting' }, h('span', {}, 'Maturity rating'), maturity), check('Show unrated titles', 'allow_unrated'), check('Music', 'allow_music'), check('Requests', 'allow_requests'), h('p', { class: 'help' }, 'Enforced by the HomeAV server on every device. Episodes use their series’ rating.')) : null,
    h('div', { class: 'card limits' }, h('h4', {}, 'Profile lock'), h('div', { class: 'setting' }, pinLabel, pinInput),
      p && p.has_pin ? h('button', { type: 'button', class: 'btn ghost', onclick: () => { removePin = true; pin = null; pinInput.value = ''; pinLabel.textContent = 'PIN will be removed'; } }, 'Remove PIN') : null),
    h('div', { class: 'row end' },
      owner && p && !p.is_owner ? h('button', { type: 'button', class: 'btn ghost danger', onclick: async () => { if (!confirm(`Delete ${p.name}?`)) return; try { await api('/api/v1/profiles/' + encodeURIComponent(p.id), { method: 'DELETE' }); dlg.close(); toast(`${p.name} was deleted`, 'ok'); await loadProfiles(); route(); } catch (e) { toast(errText(e), 'error'); } } }, 'Delete') : null,
      h('button', { type: 'button', class: 'btn secondary', onclick: () => dlg.close() }, 'Cancel'),
      h('button', { type: 'submit', class: 'btn primary' }, isNew ? 'Create' : 'Save')));
  kids.querySelector('input').addEventListener('change', e => { if (e.target.checked) { if (d.maturity === 'all') { d.maturity = 'older_kids'; maturity.value = 'older_kids'; } } else { d.maturity = 'all'; maturity.value = 'all'; } });
  form.addEventListener('submit', async e => {
    e.preventDefault(); d.name = name.value.trim(); if (!d.name) { name.focus(); return; }
    const body = { name: d.name, avatar: d.avatar, color: d.color };
    if (limits) Object.assign(body, { is_kids: d.is_kids, maturity: d.is_kids && d.maturity === 'all' ? 'older_kids' : d.maturity, allow_unrated: d.allow_unrated, allow_music: d.allow_music, allow_requests: d.allow_requests });
    if (pin) body.pin = pin; else if (removePin) body.remove_pin = true;
    try {
      const saved = await api('/api/v1/profiles' + (isNew ? '' : '/' + encodeURIComponent(p.id)), { method: isNew ? 'POST' : 'PATCH', body: JSON.stringify(body) });
      if (saved.id === session.profile?.id) session.profile = saved;
      dlg.close(); toast(isNew ? `${saved.name} was added` : 'Profile saved', 'ok'); await loadProfiles(); paintIdentity(); route();
    } catch (err) { toast(errText(err), 'error'); }
  });
  dlg.append(form); dlg.addEventListener('close', () => dlg.remove()); document.body.append(dlg); paintPreview(); dlg.showModal(); name.focus();
}
function profilesCard() {
  const me = session.profile; if (!me) return null;
  const list = me.is_owner ? session.profiles : session.profiles.filter(p => p.id === me.id);
  const rows = list.map(p => h('div', { class: 'status-row' }, avatarEl(p, 40), h('div', { style: 'flex:1;min-width:0' }, h('b', {}, p.name + (p.id === me.id ? ' (you)' : '')), h('p', { class: 'help' }, roleLabel(p) + (p.has_pin ? ' · 🔒' : ''))),
    me.is_kids ? null : h('button', { class: 'btn secondary small', onclick: () => profileEditor(p) }, 'Edit')));
  const canAdd = me.is_owner && session.profiles.length < session.maxProfiles;
  return h('section', { class: 'card', id: 'profiles' }, h('h2', {}, 'Profiles'),
    h('p', { class: 'help' }, me.is_owner ? 'Kids profiles only show titles at or below their maturity rating. The server enforces it on every device.' : 'Only the account owner’s profile can add profiles or change content limits.'),
    ...rows,
    h('div', { class: 'row' }, session.profiles.length > 1 ? h('button', { class: 'btn secondary', onclick: () => showWho() }, 'Switch profile') : null,
      canAdd ? h('button', { class: 'btn secondary', onclick: () => profileEditor(null) }, 'Add profile') : null));
}
function signOut(announce = true) {
  const refresh = session.refresh;
  if (refresh) fetch('/api/v1/auth/logout', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ refresh_token: refresh }) }).catch(() => {});
  session.access = session.refresh = ''; session.user = null; session.profile = null; session.profiles = []; localStorage.removeItem('homeav_access'); localStorage.removeItem('homeav_refresh'); sessionStorage.removeItem('homeav.profileChosen'); $('#who')?.remove();
  stopAudio(); closePlayer(); $('#app').hidden = true; $('#auth').hidden = false; setMode('login'); if (announce) toast('You have signed out.', 'ok');
}
$('#logout').onclick = () => signOut();
$('#switchProfile').onclick = () => showWho();

let routeToken = 0;
function go(path) { location.hash = '#/' + path; }
async function route() {
  if (!session.user) return;
  const parts = (location.hash.replace(/^#\/?/, '') || 'watch').split('/').map(decodeURIComponent);
  const page = NAV.some(n => n[0] === parts[0]) ? parts[0] : 'watch';
  document.querySelectorAll('[data-nav]').forEach(a => a.dataset.nav === page ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current'));
  const main = $('#main'); const token = ++routeToken; main.replaceChildren(); window.scrollTo(0, 0);
  try {
    let view;
    if (page === 'watch') view = parts[1] === 'item' ? await itemPage(parts[2]) : watchPage();
    else if (page === 'listen') view = parts[1] === 'album' ? await albumPage(parts[2]) : parts[1] === 'artist' ? await artistPage(parts[2]) : listenPage(parts[1] || 'albums');
    else if (page === 'requests') view = requestsPage();
    else view = settingsPage();
    if (token === routeToken) { main.append(view); if (page === 'settings' && parts[1] === 'profiles') $('#profiles')?.scrollIntoView({ block: 'start' }); }
    document.title = page[0].toUpperCase() + page.slice(1) + ' · HomeAV';
  } catch (err) { if (token === routeToken) main.append(emptyState('wifi', 'Something went wrong', errText(err), 'Try again', route)); }
}
window.addEventListener('hashchange', route);
const pageHead = (title, sub, ...extra) => h('div', { class: 'page-head' }, h('div', {}, h('h1', {}, title), sub ? h('p', { class: 'sub' }, sub) : null), ...extra);
const searchBox = (placeholder, onInput, value = '') => { const input = h('input', { class: 'field', type: 'search', placeholder, 'aria-label': placeholder, value }); input.addEventListener('input', debounce(() => onInput(input.value.trim()), 350)); return h('label', { class: 'search' }, icon('search'), input); };

// ---------------------------------------------------------------- Watch
const itemCache = new Map();
const remember = items => items.forEach(i => itemCache.set(i.id, i));
const kindOf = i => /series/i.test(i.type || '') ? 'Series' : /episode/i.test(i.type || '') ? 'Episode' : 'Film';
function posterTile(item, { progress = 0 } = {}) {
  return h('a', { class: 'tile', href: '#/watch/item/' + encodeURIComponent(item.id), 'aria-label': item.name }, art(item.image_url, { progress }), h('h3', {}, item.name), h('p', {}, [kindOf(item), item.year].filter(Boolean).join(' · ')));
}
const shelf = (title, items, extra) => items.length ? h('section', { class: 'section' }, h('div', { class: 'section-head' }, h('h2', {}, title), extra || null), h('div', { class: 'shelf' }, items)) : null;
function watchPage() {
  const state = { type: '', sort: 'name', q: '', items: [], total: 0, loading: false, done: false, gen: 0 };
  const root = h('div'); const top = h('div'); const grid = h('div', { class: 'grid' }); const sentinel = h('div', { class: 'sentinel' }); const count = h('small');
  const types = [['', 'All'], ['movie', 'Films'], ['series', 'Series']];
  const chipRow = h('div', { class: 'chips', role: 'tablist' });
  const paintChips = () => chipRow.replaceChildren(...types.map(([v, l]) => h('button', { class: 'chip', role: 'tab', 'aria-selected': String(state.type === v), onclick: () => { state.type = v; paintChips(); reset(); } }, l)));
  const sortSel = h('select', { class: 'field', 'aria-label': 'Sort', onchange: e => { state.sort = e.target.value; reset(); } }, ...[['name', 'Title'], ['newest', 'Newest'], ['oldest', 'Oldest'], ['added', 'Recently added'], ['rating', 'Top rated']].map(([v, l]) => h('option', { value: v }, l)));
  async function more() {
    if (state.loading || state.done) return; state.loading = true; const gen = state.gen;
    if (!state.items.length) grid.replaceChildren(...skeletons(12));
    try {
      const qs = new URLSearchParams({ limit: '60', start_index: String(state.items.length), sort: state.sort }); if (state.type) qs.set('type', state.type); if (state.q) qs.set('search', state.q);
      const page = await api('/api/v1/providers/jellyfin/items?' + qs); if (gen !== state.gen) return;
      if (!state.items.length) grid.replaceChildren();
      const seen = new Set(state.items.map(i => i.id)), fresh = page.items.filter(i => !seen.has(i.id));
      remember(fresh); state.items.push(...fresh); state.total = page.total; grid.append(...fresh.map(i => posterTile(i)));
      state.done = !page.items.length || state.items.length >= page.total;
      count.textContent = `${state.total.toLocaleString()} title${state.total === 1 ? '' : 's'}`;
      if (!state.items.length) grid.replaceChildren(h('div', { style: 'grid-column:1/-1' }, emptyState('film', state.q ? 'No matches' : 'Nothing here yet', state.q ? 'Try a different title.' : 'Add films or series to Jellyfin, then refresh.', state.q ? null : 'Refresh', () => reset())));
      sentinel.textContent = state.done ? '' : 'Loading…';
    } catch (err) { if (gen === state.gen) { if (!state.items.length) grid.replaceChildren(h('div', { style: 'grid-column:1/-1' }, emptyState('wifi', 'Couldn’t load your library', errText(err), 'Try again', () => reset()))); else toast(errText(err), 'error'); state.done = true; } }
    finally { if (gen === state.gen) state.loading = false; }
  }
  function reset() { state.gen++; state.items = []; state.total = 0; state.loading = false; state.done = false; grid.replaceChildren(); more(); }
  if (io) new IntersectionObserver(es => { if (es[0].isIntersecting) more(); }, { rootMargin: '600px' }).observe(sentinel);
  const search = searchBox('Search films and series', q => { state.q = q; reset(); });
  paintChips();
  root.append(pageHead('Watch', 'Films and series from Jellyfin'), top,
    h('section', { class: 'section' }, h('div', { class: 'section-head' }, h('h2', {}, 'Library'), count),
      h('div', { class: 'toolbar' }, search, chipRow, sortSel), grid, sentinel));
  // shelves above the library
  (async () => {
    const cont = Object.values(resume.all()).filter(r => r.dur && r.pos / r.dur < .95 && r.pos > 5).sort((a, b) => b.at - a.at).slice(0, 12);
    const favs = Object.values(favourites.all()).slice(0, 20);
    let next = []; try { next = (await api('/api/v1/providers/jellyfin/next-up')).items || []; remember(next); } catch { /* optional shelf */ }
    remember(cont.map(r => r.item)); remember(favs);
    top.append(...[
      shelf('Continue watching', cont.map(r => posterTile(r.item, { progress: r.pos / r.dur }))),
      shelf('Next up', next.map(i => posterTile(i))),
      shelf('Favourites', favs.map(i => posterTile(i))),
    ].filter(Boolean));
  })();
  reset();
  return root;
}

async function itemPage(id) {
  const item = itemCache.get(id) || favourites.all()[id] || resume.get(id)?.item;
  if (!item) { go('watch'); return h('div'); }
  const isSeries = kindOf(item) === 'Series'; const saved = resume.get(item.id);
  const fav = h('button', { class: 'btn secondary', 'aria-pressed': String(favourites.has(item.id)) });
  const paintFav = () => { const on = favourites.has(item.id); fav.setAttribute('aria-pressed', String(on)); fav.replaceChildren(icon('heart'), on ? 'Favourited' : 'Favourite'); if (on) fav.firstChild.setAttribute('fill', 'currentColor'); };
  fav.onclick = () => { favourites.toggle(item); paintFav(); }; paintFav();
  const actions = h('div', { class: 'row' });
  if (!isSeries) {
    const canResume = saved && saved.dur && saved.pos / saved.dur < .95 && saved.pos > 5;
    actions.append(h('button', { class: 'btn primary', onclick: () => openPlayer(item) }, icon('play'), canResume ? `Resume ${fmtTime(saved.pos)}` : 'Play'));
    if (canResume) actions.append(h('button', { class: 'btn secondary', onclick: () => openPlayer(item, { startOver: true }) }, 'Start over'));
  }
  actions.append(fav);
  const pills = [kindOf(item), item.year, item.official_rating, item.runtime_minutes ? (item.runtime_minutes >= 60 ? `${Math.floor(item.runtime_minutes / 60)}h ${item.runtime_minutes % 60}m` : item.runtime_minutes + 'm') : null, item.rating ? '★ ' + Number(item.rating).toFixed(1) : null, ...(item.genres || []).slice(0, 3)].filter(Boolean);
  const body = h('div', {}, h('h1', {}, item.name), h('div', { class: 'row' }, pills.map(p => h('span', { class: 'pill' }, p))), h('p', { class: 'overview' }, item.overview || 'No description available.'), actions);
  const page = h('div', {}, h('a', { class: 'back', href: '#/watch' }, icon('back'), 'Watch'), h('div', { class: 'detail' }, art(item.image_url), body));
  if (isSeries) {
    const eps = h('div', { class: 'episodes' }), chips = h('div', { class: 'chips', role: 'tablist' });
    body.append(h('section', { class: 'section' }, chips, eps));
    try {
      const seasons = await api(`/api/v1/providers/jellyfin/items/${encodeURIComponent(item.id)}/seasons`);
      const showSeason = async s => {
        chips.querySelectorAll('.chip').forEach(c => c.setAttribute('aria-selected', String(c.dataset.id === s.id))); eps.replaceChildren(...skeletons(3).map(x => h('div', { class: 'skeleton', style: 'height:84px;border-radius:14px' })));
        try {
          const list = await api(`/api/v1/providers/jellyfin/seasons/${encodeURIComponent(s.id)}/episodes`); eps.replaceChildren();
          if (!list.length) eps.append(h('p', { class: 'help' }, 'No episodes found for this season.'));
          for (const ep of list) {
            const full = { id: ep.id, name: ep.name, type: 'Episode', image_url: ep.image_url, overview: ep.overview, runtime_minutes: ep.runTimeTicks ? Math.round(ep.runTimeTicks / 6e8) : null };
            const r = resume.get(ep.id); const prog = r && r.dur ? r.pos / r.dur : 0;
            eps.append(h('button', { class: 'episode', onclick: () => openPlayer({ ...full, name: `${item.name} · ${ep.name}` }) }, art(ep.image_url, { kind: 'wide', progress: prog < .95 ? prog : 0 }), h('div', {}, h('h4', {}, `${ep.indexNumber ? ep.indexNumber + '. ' : ''}${ep.name}`), h('p', {}, ep.overview || '')), full.runtime_minutes ? h('span', { class: 'pill' }, full.runtime_minutes + 'm') : null));
          }
        } catch (err) { eps.replaceChildren(h('p', { class: 'help' }, errText(err))); }
      };
      chips.replaceChildren(...seasons.map(s => h('button', { class: 'chip', role: 'tab', 'data-id': s.id, onclick: () => showSeason(s) }, s.name)));
      if (seasons.length) showSeason(seasons.find(s => s.indexNumber === 1) || seasons.find(s => s.indexNumber !== 0) || seasons[0]); else eps.append(h('p', { class: 'help' }, 'No seasons found.'));
    } catch (err) { eps.append(h('p', { class: 'help' }, errText(err))); }
  }
  return page;
}

// ---------------------------------------------------------------- Video player
let playerState = null;
function loadHlsLibrary() {
  if (window.Hls) return Promise.resolve(window.Hls);
  const attempt = src => new Promise((res, rej) => { const s = h('script', { src }); s.onload = () => window.Hls ? res(window.Hls) : rej(); s.onerror = rej; document.head.append(s); });
  // Self-hosted copy first (drop hls.min.js into /app/static for fully offline use), CDN as a fallback.
  return attempt('/assets/hls.min.js').catch(() => attempt('https://cdn.jsdelivr.net/npm/hls.js@1.5.17/dist/hls.min.js'));
}
function closePlayer() {
  const p = playerState; if (!p) return; playerState = null;
  p.save(); clearInterval(p.timer); clearTimeout(p.idleTimer); document.removeEventListener('keydown', p.onKey);
  if (p.hls) p.hls.destroy(); p.video.pause(); p.video.removeAttribute('src'); p.video.load(); p.el.remove(); document.body.style.overflow = '';
  if (location.hash.includes('item')) route();
}
async function openPlayer(item, { startOver = false } = {}) {
  closePlayer(); stopAudio();
  const video = h('video', { controls: '', playsinline: '', autoplay: '', crossorigin: 'anonymous' });
  const msg = h('div', { class: 'msg' }, h('div', { class: 'skeleton', style: 'width:48px;height:48px;border-radius:50%' }));
  const menuBtn = h('button', { class: 'icon-btn', 'aria-label': 'Subtitles, audio and quality', hidden: true }, icon('captions'));
  const el = h('div', { class: 'player', role: 'dialog', 'aria-label': 'Video player' }, video, msg,
    h('div', { class: 'top' }, h('button', { class: 'icon-btn', 'aria-label': 'Close player', onclick: closePlayer }, icon('close')), menuBtn), h('div', { class: 'title' }, item.name));
  document.body.append(el); document.body.style.overflow = 'hidden';
  const p = playerState = { el, video, hls: null, item, options: null, quality: prefs.get().quality, audio: null, subtitle: null, active: null, timer: null, idleTimer: null, menu: null };
  p.save = () => { const d = video.duration; if (!isFinite(d) || d <= 0 || !video.currentTime) return; if (video.currentTime / d > .95) resume.clear(item.id); else resume.set(item, video.currentTime, d); };
  p.onKey = e => { if (e.key === 'Escape') { if (p.menu) closeMenu(); else closePlayer(); } };
  document.addEventListener('keydown', p.onKey);
  const wake = () => { el.classList.remove('idle'); clearTimeout(p.idleTimer); p.idleTimer = setTimeout(() => { if (!video.paused && !p.menu) el.classList.add('idle'); }, 3000); };
  el.addEventListener('pointermove', wake); el.addEventListener('click', wake); wake();
  const fail = text => { msg.replaceChildren(h('p', {}, text), h('div', { class: 'row', style: 'justify-content:center' }, h('button', { class: 'btn primary', onclick: () => begin(video.currentTime || 0) }, 'Try again'), h('button', { class: 'btn secondary', onclick: closePlayer }, 'Close'))); msg.hidden = false; };
  const burnIndex = () => { const t = p.options?.subtitles.find(s => s.index === p.subtitle); return t && !t.text_based ? t.index : null; };
  const params = () => ({ quality: p.quality, audio: p.audio, burn: burnIndex() });
  const same = (a, b) => a && b && a.quality === b.quality && a.audio === b.audio && a.burn === b.burn;
  let streamBase = '';

  async function begin(startAt) {
    msg.hidden = false; msg.replaceChildren(h('div', { class: 'skeleton', style: 'width:48px;height:48px;border-radius:50%' }));
    try {
      const want = params(), qs = new URLSearchParams({ quality: want.quality, direct: 'false' }); // browsers vary in HEVC/AC-3 support, so the web player keeps Jellyfin HLS
      if (want.audio != null) qs.set('audio', want.audio); if (want.burn != null) { qs.set('subtitle', want.burn); qs.set('burn', 'true'); }
      const ticket = await api(`/api/v1/providers/jellyfin/items/${encodeURIComponent(item.id)}/playback-token?${qs}`, { method: 'POST', body: '{}' });
      if (playerState !== p) return;
      p.active = want; streamBase = ticket.stream_url.split('/master.m3u8')[0];
      await attach(ticket.stream_url, startAt);
      applySubtitleTrack();
    } catch (err) { if (playerState === p) fail(errText(err)); }
  }
  async function attach(url, startAt) {
    if (p.hls) { p.hls.destroy(); p.hls = null; }
    const seek = () => { if (startAt > 1) video.currentTime = startAt; };
    video.addEventListener('loadedmetadata', seek, { once: true });
    if (video.canPlayType('application/vnd.apple.mpegurl')) { video.src = url; }
    else {
      let Hls; try { Hls = await loadHlsLibrary(); } catch { throw new Error('This browser needs hls.js to play HLS. Use Safari, allow internet access, or place hls.min.js in the HomeAV static folder.'); }
      if (!Hls.isSupported()) throw new Error('This browser cannot play HLS video. Try Safari, Chrome, Edge or Firefox.');
      p.hls = new Hls({ maxBufferLength: 30, enableWorker: true });
      p.hls.on(Hls.Events.ERROR, (_, d) => { if (!d.fatal) return; if (d.type === Hls.ErrorTypes.NETWORK_ERROR && d.response?.code >= 400) fail(`The server could not start the stream (HTTP ${d.response.code}). Check Jellyfin and transcoding.`); else if (d.type === Hls.ErrorTypes.MEDIA_ERROR) p.hls.recoverMediaError(); else fail('Playback failed. Try again or choose a lower quality.'); });
      p.hls.loadSource(url); p.hls.attachMedia(video);
    }
    video.addEventListener('playing', () => { msg.hidden = true; }, { once: true });
    video.play().catch(() => {});
  }
  function applySubtitleTrack() {
    video.querySelectorAll('track').forEach(t => t.remove());
    const t = p.options?.subtitles.find(s => s.index === p.subtitle);
    if (!t || !t.text_based) return;
    const track = h('track', { kind: 'subtitles', label: t.label, srclang: (t.language || 'und').slice(0, 3), src: `${streamBase}/subtitles/${t.index}.vtt`, default: true });
    track.addEventListener('error', () => toast('Couldn’t load this subtitle track. Try another or one marked “burned in”.', 'error'));
    video.append(track); track.track.mode = 'showing';
  }
  async function change() {
    closeMenu(); const at = video.currentTime || 0;
    if (!same(params(), p.active)) { msg.hidden = false; await begin(at); } else applySubtitleTrack();
  }
  function closeMenu() { p.menu?.remove(); p.menu = null; }
  function openMenu() {
    if (p.menu) return closeMenu(); const o = p.options; if (!o) return;
    const group = (title, rows, current, pick) => [h('h4', {}, title), ...rows.map(([val, label]) => h('button', { role: 'menuitemradio', 'aria-checked': String(val === current), onclick: () => pick(val) }, label))];
    const rows = [
      ...group('Subtitles', [[null, 'Off'], ...o.subtitles.map(t => [t.index, t.text_based ? t.label : t.label + ' (burned in)'])], p.subtitle, v => { p.subtitle = v; change(); }),
      ...(o.audio.length > 1 ? group('Audio', o.audio.map(t => [t.index, t.label]), p.audio ?? o.default_audio ?? o.audio[0]?.index, v => { p.audio = v; change(); }) : []),
      ...group('Quality', o.qualities.map(q => [q.id, q.label]), p.quality, v => { p.quality = v; change(); }),
    ];
    p.menu = h('div', { class: 'menu', role: 'menu' }, rows); el.append(p.menu);
  }
  menuBtn.onclick = e => { e.stopPropagation(); openMenu(); };

  // Resume position, track options and preferences, then start.
  const saved = startOver ? null : resume.get(item.id); const startAt = saved && saved.dur && saved.pos / saved.dur < .95 ? saved.pos : 0;
  try {
    p.options = await api(`/api/v1/providers/jellyfin/items/${encodeURIComponent(item.id)}/playback-options`);
    const c = initialTracks(p.options); p.audio = c.audio; p.subtitle = c.subtitle; menuBtn.hidden = false;
  } catch { /* the player still works without the track menu */ }
  if (playerState !== p) return;
  p.timer = setInterval(p.save, 8000); video.addEventListener('pause', p.save); video.addEventListener('ended', () => { resume.clear(item.id); });
  if ('mediaSession' in navigator) navigator.mediaSession.metadata = new MediaMetadata({ title: item.name, artist: 'HomeAV' });
  begin(startAt);
}

// ---------------------------------------------------------------- Listen
let musicCache = {};
async function musicList(kind) { return musicCache[kind] ||= (await api('/api/v1/providers/navidrome/' + kind))[kind]; }
const albumTile = a => h('a', { class: 'tile', href: '#/listen/album/' + encodeURIComponent(a.id), 'aria-label': `${a.name} by ${a.artist || 'Unknown artist'}` }, art(a.coverArt ? `/api/v1/providers/navidrome/cover-art/${encodeURIComponent(a.coverArt)}?size=400` : null, { kind: 'square', fallback: 'note' }), h('h3', {}, a.name), h('p', {}, [a.artist, a.year].filter(Boolean).join(' · ')));
const artistTile = a => h('a', { class: 'tile', href: '#/listen/artist/' + encodeURIComponent(a.id), 'aria-label': a.name }, art(a.coverArt ? `/api/v1/providers/navidrome/cover-art/${encodeURIComponent(a.coverArt)}?size=400` : null, { kind: 'round', fallback: 'mic' }), h('h3', { style: 'text-align:center' }, a.name), h('p', { style: 'text-align:center' }, a.albumCount ? `${a.albumCount} album${a.albumCount === 1 ? '' : 's'}` : ''));
function chunked(grid, sentinel, items, make) {
  let shown = 0; const step = 120;
  const add = () => { grid.append(...items.slice(shown, shown + step).map(make)); shown = Math.min(items.length, shown + step); sentinel.textContent = shown < items.length ? 'Loading…' : ''; };
  grid.replaceChildren(); add(); if (io || 'IntersectionObserver' in window) new IntersectionObserver(es => { if (es[0].isIntersecting && shown < items.length) add(); }, { rootMargin: '700px' }).observe(sentinel);
}
function listenPage(tab) {
  const root = h('div'); const body = h('div'); const tabs = [['albums', 'Albums'], ['artists', 'Artists'], ['search', 'Songs']];
  const chips = h('div', { class: 'chips', role: 'tablist' }, tabs.map(([id, l]) => h('button', { class: 'chip', role: 'tab', 'aria-selected': String(tab === id), onclick: () => go('listen/' + id) }, l)));
  root.append(pageHead('Listen', 'Music from Navidrome'), chips, h('div', { style: 'height:18px' }), body);
  if (tab === 'search') {
    const results = h('div', { class: 'tracks' }), hint = h('p', { class: 'help', style: 'margin-top:12px' }, 'Search your library by song, artist or album.');
    body.append(searchBox('Search songs', async q => { if (!q) { results.replaceChildren(); return; } try { const r = await api('/api/v1/providers/navidrome/search?query=' + encodeURIComponent(q)); results.replaceChildren(...(r.songs.length ? songRows(r.songs) : [emptyState('note', 'No songs found', 'Try another search.')])); } catch (e) { toast(errText(e), 'error'); } }), hint, results);
    return root;
  }
  const grid = h('div', { class: 'grid square' }, ...skeletons(12, true)); const sentinel = h('div', { class: 'sentinel' }); const count = h('small');
  body.append(h('div', { class: 'toolbar' }, h('div', { style: 'display:contents' })), grid, sentinel);
  (async () => {
    try {
      const all = await musicList(tab); let list = all;
      const paint = () => { count.textContent = `${list.length.toLocaleString()} of ${all.length.toLocaleString()}`; if (!list.length) { grid.replaceChildren(h('div', { style: 'grid-column:1/-1' }, emptyState(tab === 'albums' ? 'note' : 'mic', 'Nothing found', all.length ? 'Try a different filter.' : 'Your music library is empty or still scanning.'))); sentinel.textContent = ''; return; } chunked(grid, sentinel, list, tab === 'albums' ? albumTile : artistTile); };
      body.querySelector('.toolbar').replaceChildren(searchBox(`Filter ${tab}`, q => { const n = q.toLowerCase(); list = n ? all.filter(x => (x.name + ' ' + (x.artist || '')).toLowerCase().includes(n)) : all; paint(); }), count,
        h('button', { class: 'btn ghost', onclick: async () => { try { await api('/api/v1/providers/navidrome/refresh', { method: 'POST', body: '{}' }); musicCache = {}; route(); } catch (e) { toast(errText(e), 'error'); } } }, 'Refresh'));
      paint();
    } catch (err) { grid.replaceChildren(h('div', { style: 'grid-column:1/-1' }, emptyState('wifi', 'Couldn’t load your music', errText(err), 'Try again', route))); }
  })();
  return root;
}
function songRows(songs, { numbered = false } = {}) {
  return songs.map((s, i) => h('button', { class: 'song' + (audioState.queue[audioState.index]?.id === s.id ? ' current' : ''), onclick: () => playQueue(songs, i), 'aria-label': `Play ${s.title}` },
    h('span', { class: 'n' }, numbered ? String(s.track || i + 1) : icon('play').cloneNode(true)), h('span', {}, h('b', {}, s.title), h('small', {}, [s.artist, s.album].filter(Boolean).join(' · '))), h('span', { class: 'help' }, s.duration ? fmtTime(s.duration) : '')));
}
async function albumPage(id) {
  const [songsRes, albums] = await Promise.all([api(`/api/v1/providers/navidrome/albums/${encodeURIComponent(id)}/songs`), musicList('albums').catch(() => [])]);
  const album = albums.find(a => a.id === id) || { name: songsRes.songs[0]?.album || 'Album', artist: songsRes.songs[0]?.artist, coverArt: songsRes.songs[0]?.coverArt };
  const songs = songsRes.songs;
  return h('div', {}, h('a', { class: 'back', href: '#/listen/albums' }, icon('back'), 'Listen'),
    h('div', { class: 'detail' }, art(album.coverArt ? `/api/v1/providers/navidrome/cover-art/${encodeURIComponent(album.coverArt)}?size=700` : null, { kind: 'square', fallback: 'note' }),
      h('div', {}, h('h1', {}, album.name), h('div', { class: 'row' }, [album.artist, album.year, `${songs.length} song${songs.length === 1 ? '' : 's'}`].filter(Boolean).map(x => h('span', { class: 'pill' }, x))),
        h('div', { class: 'row', style: 'margin:20px 0' }, h('button', { class: 'btn primary', onclick: () => playQueue(songs, 0) }, icon('play'), 'Play'), h('button', { class: 'btn secondary', onclick: () => playQueue(songs, 0, true) }, 'Shuffle')),
        h('div', { class: 'tracks' }, songRows(songs, { numbered: true })))));
}
async function artistPage(id) {
  const [res, artists] = await Promise.all([api(`/api/v1/providers/navidrome/artists/${encodeURIComponent(id)}/albums`), musicList('artists').catch(() => [])]);
  const artist = artists.find(a => a.id === id) || { name: res.albums[0]?.artist || 'Artist' };
  return h('div', {}, h('a', { class: 'back', href: '#/listen/artists' }, icon('back'), 'Listen'), pageHead(artist.name, `${res.albums.length} album${res.albums.length === 1 ? '' : 's'}`),
    res.albums.length ? h('div', { class: 'grid square' }, res.albums.map(albumTile)) : emptyState('note', 'No albums', 'Navidrome returned no albums for this artist.'));
}

// ---------------------------------------------------------------- Audio player
const audio = new Audio(); audio.preload = 'auto';
const audioState = { queue: [], index: -1 };
function stopAudio() { audio.pause(); audio.removeAttribute('src'); audioState.queue = []; audioState.index = -1; $('#mini').hidden = true; document.documentElement.style.removeProperty('--mini'); }
async function playQueue(songs, index, shuffle = false) {
  closePlayer(); let q = songs.slice();
  if (shuffle) { for (let i = q.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [q[i], q[j]] = [q[j], q[i]]; } index = 0; }
  audioState.queue = q; audioState.index = index; await loadTrack();
}
async function loadTrack() {
  const song = audioState.queue[audioState.index]; if (!song) return; renderMini();
  try {
    const t = await api(`/api/v1/providers/navidrome/songs/${encodeURIComponent(song.id)}/playback-token`, { method: 'POST', body: '{}' });
    if (audioState.queue[audioState.index] !== song) return;
    audio.src = t.stream_url + '?token=' + encodeURIComponent(t.playback_token); await audio.play();
    if ('mediaSession' in navigator) navigator.mediaSession.metadata = new MediaMetadata({ title: song.title, artist: song.artist || '', album: song.album || '' });
  } catch (err) { if (err && err.name === 'NotAllowedError') return; toast(errText(err), 'error'); }
  document.querySelectorAll('.song').forEach(el => el.classList.remove('current'));
}
function step(d) { const n = audioState.index + d; if (n < 0) { audio.currentTime = 0; return; } if (n >= audioState.queue.length) { stopAudio(); return; } audioState.index = n; loadTrack(); }
audio.addEventListener('ended', () => step(1));
audio.addEventListener('error', () => { if (audio.src) { toast('This track could not be played. Skipping.', 'error'); step(1); } });
if ('mediaSession' in navigator) { const ms = navigator.mediaSession; ms.setActionHandler('play', () => audio.play()); ms.setActionHandler('pause', () => audio.pause()); ms.setActionHandler('nexttrack', () => step(1)); ms.setActionHandler('previoustrack', () => step(-1)); }
function renderMini() {
  const song = audioState.queue[audioState.index]; const mini = $('#mini'); if (!song) { mini.hidden = true; return; }
  const play = h('button', { class: 'icon-btn play', 'aria-label': 'Play or pause', onclick: () => audio.paused ? audio.play() : audio.pause() }, icon('pause'));
  const seek = h('input', { type: 'range', min: '0', max: '1000', value: '0', 'aria-label': 'Seek', oninput: e => { if (isFinite(audio.duration)) audio.currentTime = audio.duration * e.target.value / 1000; } });
  const cur = h('span', {}, '0:00'), dur = h('span', {}, '0:00');
  const sync = () => { play.replaceChildren(icon(audio.paused ? 'play' : 'pause')); };
  audio.onplay = audio.onpause = sync;
  audio.ontimeupdate = () => { cur.textContent = fmtTime(audio.currentTime); dur.textContent = fmtTime(audio.duration); if (isFinite(audio.duration) && audio.duration) seek.value = String(audio.currentTime / audio.duration * 1000); };
  mini.replaceChildren(
    h('div', { class: 'meta' }, art(song.coverArt ? `/api/v1/providers/navidrome/cover-art/${encodeURIComponent(song.coverArt)}?size=120` : null, { kind: 'square', fallback: 'note' }), h('div', { style: 'min-width:0' }, h('b', {}, song.title), h('small', {}, song.artist || ''))),
    h('div', { class: 'ctl' }, h('button', { class: 'icon-btn', 'aria-label': 'Previous', onclick: () => step(-1) }, icon('prev')), play, h('button', { class: 'icon-btn', 'aria-label': 'Next', onclick: () => step(1) }, icon('next'))),
    h('div', { class: 'right' }, h('button', { class: 'icon-btn', 'aria-label': 'Stop and close player', onclick: stopAudio }, icon('close'))),
    h('div', { class: 'seek' }, cur, seek, dur));
  sync(); mini.hidden = false; document.documentElement.style.setProperty('--mini', '96px');
}

// ---------------------------------------------------------------- Requests
function requestsPage() {
  const results = h('div', { class: 'results', 'aria-live': 'polite' }), hint = h('p', { class: 'help', style: 'margin-top:12px' }, 'Search the Seerr catalogue by title, then request it.');
  const run = async q => {
    if (q.length < 2) { results.replaceChildren(); hint.textContent = 'Type at least two letters.'; return; }
    hint.textContent = 'Searching…';
    try {
      const data = await api('/api/v1/requests/search?query=' + encodeURIComponent(q)); results.replaceChildren();
      hint.textContent = data.results.length ? `${data.results.length} result${data.results.length === 1 ? '' : 's'}` : 'No matching titles found. Try another title.';
      for (const r of data.results) {
        const status = r.media_status; const label = status === 5 ? 'Available' : status === 4 ? 'Partially available' : status === 3 ? 'Processing' : status === 2 ? 'Requested' : '';
        const btn = h('button', { class: 'btn primary small', disabled: !!label }, label || 'Request');
        btn.onclick = async () => { btn.disabled = true; btn.textContent = 'Sending…'; try { await api('/api/v1/requests/seerr', { method: 'POST', body: JSON.stringify({ media_id: String(r.id), media_type: r.media_type }) }); btn.textContent = 'Requested ✓'; toast(`“${r.title}” was sent to Seerr.`, 'ok'); } catch (e) { btn.disabled = false; btn.textContent = 'Try again'; toast(errText(e), 'error'); } };
        results.append(h('article', { class: 'result' }, art(r.poster_url, { remote: true }), h('div', {}, h('span', { class: 'pill' }, r.media_type === 'movie' ? 'Film' : 'Series'), h('h3', {}, r.title + (r.year ? ` (${r.year})` : '')), h('p', {}, r.overview || 'No description available.'), btn)));
      }
    } catch (e) { hint.textContent = errText(e); }
  };
  return h('div', {}, pageHead('Requests', 'Ask for a film or series'), searchBox('Search for a film or series', run), hint, results);
}

// ---------------------------------------------------------------- Settings
function settingsPage() {
  const p = prefs.get(); const select = (label, key, options, note) => h('div', { class: 'setting' }, h('label', {}, h('div', {}, label), note ? h('small', { class: 'help' }, note) : null), h('select', { class: 'field', onchange: e => { prefs.set({ [key]: e.target.value }); toast('Saved', 'ok'); } }, options.map(([v, l]) => h('option', { value: v, selected: p[key] === v }, l))));
  const theme = store.get('homeav.theme', 'system');
  const status = h('div');
  const check = async btn => {
    btn.disabled = true; status.replaceChildren(h('p', { class: 'help' }, 'Checking services from the HomeAV container…'));
    try {
      const r = await api('/api/v1/providers/status'); status.replaceChildren(...r.providers.map(pr => h('div', { class: 'status-row' }, h('span', { class: 'dot ' + (pr.status === 'connected' ? 'connected' : pr.status === 'not_configured' ? '' : 'error') }), h('div', {}, h('b', {}, pr.name[0].toUpperCase() + pr.name.slice(1) + ' — ' + (pr.status === 'connected' ? 'Connected' : pr.status === 'not_configured' ? 'Not configured' : 'Connection error')), h('p', { class: 'help' }, pr.message || '')))));
    } catch (e) { status.replaceChildren(h('p', { class: 'help' }, errText(e))); } finally { btn.disabled = false; }
  };
  const checkBtn = h('button', { class: 'btn secondary', onclick: e => check(e.currentTarget) }, 'Check connections');
  const kidsMode = !!session.profile?.is_kids;
  return h('div', {}, pageHead('Settings'), h('div', { class: 'settings' },
    profilesCard(),
    h('section', { class: 'card' }, h('h2', {}, 'Playback'),
      select('Streaming quality', 'quality', [['auto', 'Auto'], ['original', 'Original'], ['4k', '4K · up to 120 Mbps'], ['4khdr', '4K HDR10 · source/device dependent'], ['4kdv', '4K Dolby Vision · direct-play dependent'], ['1080p', '1080p · 12 Mbps'], ['720p', '720p · 4 Mbps'], ['480p', '480p · 1.5 Mbps']], 'Lower quality saves bandwidth. Also in the player menu.'),
      select('Subtitles', 'subtitleMode', [['auto', 'Auto (foreign audio)'], ['always', 'Always on'], ['off', 'Off']]),
      select('Subtitle language', 'subtitleLanguage', LANGS.map(l => [l[0], l[1]])),
      select('Preferred audio', 'audioLanguage', [['', 'File default'], ...LANGS.map(l => [l[0], l[1]])])),
    h('section', { class: 'card' }, h('h2', {}, 'Appearance'), h('div', { class: 'setting' }, h('label', {}, 'Theme'), h('select', { class: 'field', onchange: e => { const v = e.target.value; store.set('homeav.theme', v); if (v === 'system') delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = v; } }, [['system', 'System'], ['light', 'Light'], ['dark', 'Dark']].map(([v, l]) => h('option', { value: v, selected: theme === v }, l))))),
    kidsMode ? null : h('section', { class: 'card' }, h('h2', {}, 'Services'), h('p', { class: 'help' }, 'Check whether HomeAV can reach Jellyfin, Navidrome and Seerr.'), checkBtn, status),
    kidsMode ? null : h('section', { class: 'card' }, h('h2', {}, 'Account'), h('div', { class: 'setting' }, h('span', {}, `Signed in as ${session.user.username}`), h('button', { class: 'btn secondary', onclick: () => signOut() }, 'Sign out')))));
}

// ---------------------------------------------------------------- boot
(async () => {
  try { const t = localStorage.getItem('homeav.theme'); if (t === 'light' || t === 'dark') document.documentElement.dataset.theme = t; } catch { /* ignore */ }
  buildNav(); setMode('login'); await loadAuthConfig();
  if (session.access) { try { await enterApp(await api('/api/v1/auth/me')); return; } catch { signOut(false); } }
  $('#auth').hidden = false;
})();

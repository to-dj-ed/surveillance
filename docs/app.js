'use strict';

/* =========================================================================
   Stock & Veille — application personnelle, données stockées sur l’appareil.
   ========================================================================= */

const STORE_KEY = 'stock-veille:v1';
const WATCH_CACHE_KEY = 'stock-veille:veille';
const STATUS_LABEL = { stock: 'En stock', sent: 'Envoyé', sold: 'Vendu' };
const TITLES = {
  home: 'Tableau de bord',
  watch: 'Veille',
  stock: 'Stock',
  pending: 'Argent en attente',
  settings: 'Réglages',
};
const BACKUP_REMINDER_DAYS = 14;
const WATCH_STALE_MS = 2 * 60 * 1000;
const NEW_DAYS = 2;            // une annonce est « nouvelle » pendant 2 jours
const RECENT_CHANGE_DAYS = 7;  // changements affichés sur le tableau de bord

/* ---------- Utilitaires ---------- */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const round2 = n => Math.round(n * 100) / 100;
const ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ESC_MAP[c]);
const safeUrl = u => (typeof u === 'string' && /^https?:\/\//i.test(u) ? esc(u) : '#');
const uid = () => (window.crypto && crypto.randomUUID
  ? crypto.randomUUID()
  : Date.now().toString(36) + Math.random().toString(36).slice(2));
const plural = (n, one, many = one + 's') => `${n} ${n > 1 ? many : one}`;

function toDate(iso) {
  return new Date(iso.length <= 10 ? iso + 'T00:00:00' : iso);
}
function todayISO() {
  const d = new Date();
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
}
function daysSince(iso) {
  if (!iso) return Infinity;
  const t = toDate(iso).getTime();
  return Number.isNaN(t) ? Infinity : Math.floor((Date.now() - t) / 86400000);
}

/** « 1 049,50 » → 1049.5 ; vide → null ; invalide → NaN */
function parseAmount(value) {
  const s = String(value ?? '').replace(/[\s\u00a0\u202f]/g, '').replace(',', '.');
  if (s === '') return null;
  if (!/^(\d+\.?\d*|\.\d+)$/.test(s)) return NaN;
  return round2(Number(s));
}
const numToInput = n => (n == null ? '' : String(n).replace('.', ','));

const NF_EUR = new Intl.NumberFormat('fr-FR', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const NF_DZD = new Intl.NumberFormat('fr-FR', { maximumFractionDigits: 2 });
const curSymbol = cur => (cur === 'DZD' ? 'DA' : '€');

function fmtMoney(n, cur) {
  if (n == null || Number.isNaN(n)) return '—';
  return (cur === 'DZD' ? NF_DZD.format(n) : NF_EUR.format(n)) + '\u00a0' + curSymbol(cur);
}
function fmtSigned(n, cur) {
  if (n == null || Number.isNaN(n)) return '—';
  return (n > 0 ? '+' : n < 0 ? '−' : '') + fmtMoney(Math.abs(n), cur);
}
function shortMoney(n, cur) {
  const a = Math.abs(n);
  const sign = n < 0 ? '−' : '';
  const sym = curSymbol(cur);
  if (a >= 1e6) return `${sign}${(a / 1e6).toLocaleString('fr-FR', { maximumFractionDigits: 1 })}\u00a0M${sym}`;
  if (a >= 1e4) return `${sign}${Math.round(a / 1000)}\u00a0k${sym}`;
  return `${sign}${Math.round(a).toLocaleString('fr-FR')}\u00a0${sym}`;
}
function fmtDate(iso) {
  if (!iso) return '';
  const d = toDate(iso);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleDateString('fr-FR');
}
function fmtDateTime(iso) {
  const d = new Date(iso);
  return Number.isNaN(d.getTime())
    ? ''
    : d.toLocaleString('fr-FR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
}
function relTime(ts) {
  const s = Math.round((Date.now() - ts) / 1000);
  if (s < 60) return 'à l’instant';
  if (s < 3600) return `il y a ${Math.floor(s / 60)} min`;
  if (s < 86400) return `il y a ${Math.floor(s / 3600)} h`;
  return 'le ' + fmtDateTime(new Date(ts).toISOString());
}

/* ---------- Données (localStorage, uniquement sur cet appareil) ---------- */

function defaultData() {
  return {
    version: 1,
    settings: { currency: 'EUR', stateUrl: '' },
    products: [],
    pending: { DZD: 0, EUR: 0, log: [] },
    lastExport: null,
  };
}

function normalize(d) {
  const base = defaultData();
  if (!d || typeof d !== 'object') return base;
  const pending = { ...base.pending, ...(d.pending || {}) };
  pending.DZD = Number(pending.DZD) || 0;
  pending.EUR = Number(pending.EUR) || 0;
  pending.log = Array.isArray(pending.log) ? pending.log : [];
  const products = (Array.isArray(d.products) ? d.products : [])
    .filter(p => p && typeof p === 'object' && p.id)
    .map(p => ({
      ...p,
      status: STATUS_LABEL[p.status] ? p.status : 'stock',
      photos: Array.isArray(p.photos) ? p.photos.filter(id => typeof id === 'string') : [],
    }));
  return {
    ...base,
    settings: { ...base.settings, ...(d.settings || {}) },
    products,
    pending,
    lastExport: d.lastExport || null,
  };
}

function loadData() {
  let raw = null;
  try {
    raw = localStorage.getItem(STORE_KEY);
  } catch (e) {
    return defaultData();
  }
  if (!raw) return defaultData();
  try {
    return normalize(JSON.parse(raw));
  } catch (e) {
    // On garde une copie du contenu illisible au lieu de l’écraser.
    try { localStorage.setItem(`${STORE_KEY}:illisible:${Date.now()}`, raw); } catch (_) { /* rien */ }
    return defaultData();
  }
}

let data = loadData();

function save() {
  try {
    localStorage.setItem(STORE_KEY, JSON.stringify(data));
    return true;
  } catch (e) {
    toast('Enregistrement impossible : le stockage du navigateur est indisponible.');
    return false;
  }
}

/* ---------- Photos (IndexedDB : prévu pour les gros fichiers, sur l’appareil uniquement) ---------- */

const PHOTO_DB = 'stock-veille-photos';
const PHOTO_STORE = 'photos';
const MAX_PHOTOS = 8;           // par produit
const PHOTO_MAX_SIDE = 1600;    // pixels : net à l’écran, ~300 Ko par photo
const PHOTO_QUALITY = 0.82;

let photoDbPromise = null;
function photoDb() {
  if (!photoDbPromise) {
    photoDbPromise = new Promise((resolve, reject) => {
      const req = indexedDB.open(PHOTO_DB, 1);
      req.onupgradeneeded = () => req.result.createObjectStore(PHOTO_STORE);
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }
  return photoDbPromise;
}

async function photoTx(mode, work) {
  const db = await photoDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(PHOTO_STORE, mode);
    const request = work(tx.objectStore(PHOTO_STORE));
    tx.oncomplete = () => resolve(request ? request.result : undefined);
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}
const putPhoto = (id, blob) => photoTx('readwrite', store => store.put(blob, id));
const getPhoto = id => photoTx('readonly', store => store.get(id));
const deletePhotos = ids => (ids.length
  ? photoTx('readwrite', store => { ids.forEach(id => store.delete(id)); return null; }).catch(() => {})
  : Promise.resolve());
const clearPhotos = () => photoTx('readwrite', store => store.clear()).catch(() => {});

const photoUrls = new Map();
async function photoUrl(id) {
  if (photoUrls.has(id)) return photoUrls.get(id);
  const blob = await getPhoto(id).catch(() => null);
  if (!blob) return null;
  const url = URL.createObjectURL(blob);
  photoUrls.set(id, url);
  return url;
}
function forgetPhotoUrls(ids) {
  ids.forEach(id => {
    if (photoUrls.has(id)) URL.revokeObjectURL(photoUrls.get(id));
    photoUrls.delete(id);
  });
}
/** Les vignettes sont dessinées vides, puis remplies dès que la photo est lue. */
async function hydratePhotos(root) {
  for (const img of $$('img[data-photo]', root)) {
    if (img.getAttribute('src')) continue;
    const url = await photoUrl(img.dataset.photo);
    if (url) img.src = url;
  }
}

function decodeWithImg(file) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => { URL.revokeObjectURL(url); resolve(img); };
    img.onerror = () => { URL.revokeObjectURL(url); reject(new Error('format')); };
    img.src = url;
  });
}

/** Réduit une photo du téléphone (souvent 5 à 15 Mo) à ~300 Ko, en respectant son orientation. */
async function compressImage(file) {
  let source;
  try {
    source = await createImageBitmap(file, { imageOrientation: 'from-image' });
  } catch (e) {
    source = await decodeWithImg(file);
  }
  const width = source.width || source.naturalWidth;
  const height = source.height || source.naturalHeight;
  const scale = Math.min(1, PHOTO_MAX_SIDE / Math.max(width, height));
  const canvas = document.createElement('canvas');
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  canvas.getContext('2d').drawImage(source, 0, 0, canvas.width, canvas.height);
  if (source.close) source.close();
  return new Promise((resolve, reject) => {
    canvas.toBlob(blob => (blob ? resolve(blob) : reject(new Error('compression'))), 'image/jpeg', PHOTO_QUALITY);
  });
}

const blobToDataUrl = blob => new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onload = () => resolve(reader.result);
  reader.onerror = () => reject(reader.error);
  reader.readAsDataURL(blob);
});

/* ---------- Calculs ---------- */

function profit(p) {
  if (p.sellPrice == null || p.buyPrice == null) return null;
  return round2(p.sellPrice - p.buyPrice - (p.fees || 0));
}
const sumBy = (list, fn) => round2(list.reduce((acc, item) => acc + (fn(item) ?? 0), 0));

function stats() {
  const by = { stock: [], sent: [], sold: [] };
  data.products.forEach(p => (by[p.status] || by.stock).push(p));
  const month = todayISO().slice(0, 7);
  const soldMonth = by.sold.filter(p => (p.soldDate || '').startsWith(month));
  return {
    by,
    profitTotal: sumBy(by.sold, profit),
    profitMonth: sumBy(soldMonth, profit),
    salesMonth: soldMonth.length,
    stockValue: sumBy(by.stock, p => p.buyPrice),
    sentExpected: sumBy(by.sent, p => p.sellPrice),
    soldRevenue: sumBy(by.sold, p => p.sellPrice),
  };
}

function monthlyProfit(count = 6) {
  const now = new Date();
  const months = [];
  for (let i = count - 1; i >= 0; i--) {
    const d = new Date(now.getFullYear(), now.getMonth() - i, 1);
    months.push({
      key: `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`,
      label: d.toLocaleDateString('fr-FR', { month: 'short' }).replace('.', ''),
      value: 0,
    });
  }
  data.products
    .filter(p => p.status === 'sold' && p.soldDate)
    .forEach(p => {
      const m = months.find(x => x.key === p.soldDate.slice(0, 7));
      if (m) m.value = round2(m.value + (profit(p) ?? 0));
    });
  return months;
}

function needsBackupReminder() {
  if (!data.products.length && !data.pending.log.length) return false;
  return !data.lastExport || daysSince(data.lastExport) >= BACKUP_REMINDER_DAYS;
}
function lastExportText() {
  return data.lastExport ? `dernière sauvegarde le ${fmtDate(data.lastExport)}` : 'aucune sauvegarde pour l’instant';
}

/* ---------- Veille (lecture de state.json produit par le script) ---------- */

function loadWatchCache() {
  try {
    const parsed = JSON.parse(localStorage.getItem(WATCH_CACHE_KEY) || 'null');
    return parsed && parsed.state ? parsed : null;
  } catch (e) {
    return null;
  }
}

let watchState = loadWatchCache();
let watchLoading = false;
let watchError = null;

function autoStateUrl() {
  const host = location.hostname;
  if (!host.endsWith('.github.io')) return '';
  const owner = host.split('.')[0];
  const repo = location.pathname.split('/').filter(Boolean)[0];
  if (!repo) return '';
  return `https://raw.githubusercontent.com/${owner}/${repo}/main/state.json`;
}
const stateUrl = () => (data.settings.stateUrl || '').trim() || autoStateUrl();
const watchIsStale = () => !watchState || Date.now() - watchState.fetchedAt > WATCH_STALE_MS;

async function fetchLastChange(rawUrl) {
  const m = rawUrl.match(/raw\.githubusercontent\.com\/([^/]+)\/([^/]+)\/([^/]+)\/([^?#]+)/);
  if (!m) return null;
  try {
    const api = `https://api.github.com/repos/${m[1]}/${m[2]}/commits?path=${encodeURIComponent(m[4])}&sha=${encodeURIComponent(m[3])}&per_page=1`;
    const res = await fetch(api);
    if (!res.ok) return null;
    const list = await res.json();
    return (list[0] && list[0].commit && list[0].commit.committer && list[0].commit.committer.date) || null;
  } catch (e) {
    return null;
  }
}

async function loadWatch() {
  const url = stateUrl();
  if (watchLoading) return;
  if (!url) {
    watchError = null;
    refreshWatchViews();
    return;
  }
  watchLoading = true;
  watchError = null;
  refreshWatchViews();
  try {
    const info = repoInfo();
    const result = await fetchRepoJson(info ? info.path : 'state.json', info ? info.branch : 'main', url);
    if (result.status === 404) {
      throw new Error('state.json est introuvable. Le script n’a peut-être pas encore tourné, ou l’adresse dans les réglages est fausse.');
    }
    if (!result.ok) throw new Error(`Le serveur a répondu avec l’erreur ${result.status}. Réessaie dans quelques minutes.`);
    const state = result.data;
    const [lastChange, statusDoc] = await Promise.all([fetchLastChange(url), fetchStatus()]);
    watchState = {
      fetchedAt: Date.now(),
      state,
      status: statusDoc || (watchState && watchState.status) || null,
      lastChange: lastChange || (watchState && watchState.lastChange) || null,
    };
    try { localStorage.setItem(WATCH_CACHE_KEY, JSON.stringify(watchState)); } catch (e) { /* cache facultatif */ }
    ensureSeenReady();
  } catch (e) {
    watchError = e instanceof SyntaxError
      ? 'Le fichier lu n’est pas un state.json valide. Vérifie l’adresse dans les réglages.'
      : (e && e.message && !/fetch/i.test(e.message) ? e.message : 'Pas de connexion. Les dernières données chargées restent affichées.');
  } finally {
    watchLoading = false;
    refreshWatchViews();
  }
}

/**
 * Lit un fichier du dépôt. D’abord par l’API GitHub, toujours à jour ; l’adresse publique
 * raw.githubusercontent.com garde une copie en cache jusqu’à 5 minutes et ne sert que de secours
 * (pas de réseau vers l’API, limite de requêtes atteinte…). Renvoie { ok, status, data }.
 */
async function fetchRepoJson(path, branch, publicUrl) {
  const info = repoInfo();
  if (info) {
    try {
      const headers = { Accept: 'application/vnd.github.raw+json' };
      if (getToken()) headers.Authorization = `Bearer ${getToken()}`;
      const res = await fetch(
        `https://api.github.com/repos/${info.owner}/${info.repo}/contents/${path}?ref=${encodeURIComponent(branch)}`,
        { headers, cache: 'no-store' });
      if (res.ok) return { ok: true, status: 200, data: await res.json() };
      if (res.status === 404) return { ok: false, status: 404 };
    } catch (e) {
      if (e instanceof SyntaxError) throw e;
    }
  }
  const res = await fetch(`${publicUrl}${publicUrl.includes('?') ? '&' : '?'}t=${Date.now()}`, { cache: 'no-store' });
  if (!res.ok) return { ok: false, status: res.status };
  return { ok: true, status: 200, data: await res.json() };
}

/** Historique des passages, publié par le script sur la branche « status » du dépôt. */
async function fetchStatus() {
  const info = repoInfo();
  if (!info) return null;
  try {
    const result = await fetchRepoJson('status.json', 'status',
      `https://raw.githubusercontent.com/${info.owner}/${info.repo}/status/status.json`);
    return result.ok ? result.data : null;
  } catch (e) {
    return null;
  }
}

/* ---------- Statut de chaque lien (vert, orange, rouge) ---------- */

const zoneFormatters = {};
function zonedMinutes(date, timeZone) {
  try {
    zoneFormatters[timeZone] = zoneFormatters[timeZone]
      || new Intl.DateTimeFormat('en-GB', { timeZone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
    const parts = zoneFormatters[timeZone].formatToParts(date);
    const get = type => Number((parts.find(x => x.type === type) || {}).value || 0);
    return get('hour') * 60 + get('minute');
  } catch (e) {
    return date.getHours() * 60 + date.getMinutes();
  }
}
const hhmmToMinutes = v => { const [h, m] = String(v || '0:0').split(':'); return (Number(h) || 0) * 60 + (Number(m) || 0); };

function inQuietHours(date, quiet) {
  if (!quiet) return false;
  const start = hhmmToMinutes(quiet.start);
  const end = hhmmToMinutes(quiet.end);
  if (start === end) return false;
  const current = zonedMinutes(date, quiet.timezone || 'Europe/Brussels');
  return start < end ? current >= start && current < end : current >= start || current < end;
}

/** Minutes écoulées depuis `iso`, sans compter la pause nocturne. */
function activeMinutesSince(iso, quiet) {
  const from = new Date(iso).getTime();
  const now = Date.now();
  if (Number.isNaN(from)) return Infinity;
  if (now - from > 3 * 86400000) return Infinity;
  let active = 0;
  for (let t = from; t < now; t += 5 * 60000) {
    if (!inQuietHours(new Date(t), quiet)) active += 5;
  }
  return active;
}

function shortWhen(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const time = d.toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
  const yesterday = new Date();
  yesterday.setDate(yesterday.getDate() - 1);
  if (d.toDateString() === new Date().toDateString()) return time;
  if (d.toDateString() === yesterday.toDateString()) return `hier ${time}`;
  return `${d.toLocaleDateString('fr-FR', { day: '2-digit', month: '2-digit' })} ${time}`;
}

function linkStatus(runs, quiet, interval = 15) {
  if (!runs || !runs.length) return { color: 'grey', label: 'Jamais vérifié', title: 'Jamais vérifié' };
  const last = runs[runs.length - 1];
  const when = shortWhen(last.at);
  let failures = 0;
  for (let i = runs.length - 1; i >= 0 && !runs[i].ok; i--) failures += 1;
  if (!last.ok) {
    return failures >= 3
      ? { color: 'red', label: `Échec, ${when}`, title: `${failures} échecs de suite, dernier essai ${when}` }
      : { color: 'orange', label: `Échec, ${when}`, title: `Échec au dernier passage (${when}), le script réessaie` };
  }
  const late = activeMinutesSince(last.at, quiet);
  const every = Math.max(1, Number(interval) || 15);
  if (late > Math.max(60, every * 12)) return { color: 'red', label: when, title: `Aucun passage depuis ${when} : le script semble arrêté` };
  if (late > Math.max(15, every * 3)) return { color: 'orange', label: when, title: `Dernier passage ${when}, en retard` };
  return { color: 'green', label: when, title: `Tout va bien, dernier passage ${when}` };
}

function statusBadgeHTML(url) {
  const doc = watchState && watchState.status;
  if (!doc) return '';
  const entry = doc.searches && doc.searches[url];
  const st = linkStatus(entry && entry.runs, doc.quiet_hours, doc.interval_minutes);
  return `<button class="status-badge s-${st.color}" data-history="${esc(url)}" title="${esc(st.title)}"
    aria-label="Historique des vérifications : ${esc(st.title)}"><span class="sdot"></span>${esc(st.label)}</button>`;
}

/** Ne redessine que les vues qui affichent la veille (évite de perdre la saisie ailleurs). */
function refreshWatchViews() {
  if (currentView === 'home' || currentView === 'watch') render();
}

function watchSearches(state) {
  return Object.entries((state && state.searches) || {}).map(([url, s]) => {
    const entries = Object.entries(s.products || {});
    const firstDates = entries.map(([, p]) => p.first_seen).filter(Boolean).sort();
    const startedOn = firstDates[0] || null;
    const items = entries.map(([id, p]) => {
      const history = Array.isArray(p.history) ? p.history : [];
      const prev = history.length > 1 ? history[history.length - 2][1] : null;
      const lastChange = history.length > 1 ? history[history.length - 1][0] : null;
      return {
        id,
        name: p.name || 'Annonce sans titre',
        price: typeof p.price === 'number' ? p.price : null,
        url: p.url,
        firstSeen: p.first_seen || null,
        prev,
        lastChange,
        delta: prev != null && typeof p.price === 'number' ? round2(p.price - prev) : null,
        location: p.location || null,
        // Les produits enregistrés au tout premier passage ne sont pas « nouveaux ».
        isNew: Boolean(p.first_seen && startedOn && p.first_seen > startedOn && daysSince(p.first_seen) <= NEW_DAYS),
      };
    }).sort((a, b) => (a.price ?? Infinity) - (b.price ?? Infinity));
    const hasStores = Boolean(s.filters && Array.isArray(s.filters.stores) && s.filters.stores.length);
    return { url, name: s.name || 'Recherche', failing: Boolean(s.fail_alerted), hasStores, items };
  });
}

/* ---------- Liens surveillés (watches.json modifié via l’API GitHub) ---------- */

const TOKEN_KEY = 'stock-veille:github-token'; // jamais inclus dans les sauvegardes exportées

function getToken() {
  try { return localStorage.getItem(TOKEN_KEY) || ''; } catch (e) { return ''; }
}
function setToken(token) {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch (e) { /* rien */ }
}

function repoInfo() {
  const m = stateUrl().match(/^https:\/\/raw\.githubusercontent\.com\/([^/]+)\/([^/]+)\/([^/]+)\/([^?#]+)/);
  return m ? { owner: m[1], repo: m[2], branch: m[3], path: m[4] } : null;
}

class GitHubError extends Error {}

async function githubRequest(path, options = {}) {
  const info = repoInfo();
  const token = getToken();
  if (!info) throw new GitHubError('Dépôt GitHub inconnu : vérifie l’adresse de state.json dans les réglages.');
  if (!token) throw new GitHubError('Connecte d’abord GitHub dans les réglages.');
  let res;
  try {
    res = await fetch(`https://api.github.com/repos/${info.owner}/${info.repo}${path}`, {
      method: options.method || 'GET',
      headers: {
        Accept: 'application/vnd.github+json',
        Authorization: `Bearer ${token}`,
        ...(options.body ? { 'Content-Type': 'application/json' } : {}),
      },
      body: options.body ? JSON.stringify(options.body) : undefined,
      cache: 'no-store',
    });
  } catch (e) {
    throw new GitHubError('Pas de connexion à GitHub. Réessaie quand tu as du réseau.');
  }
  if (res.ok) return res.status === 204 ? null : res.json();
  const messages = {
    401: 'GitHub refuse le token : il est invalide ou expiré. Crée-en un nouveau dans les réglages.',
    403: 'Le token n’a pas la permission nécessaire pour cette action.',
    404: 'Dépôt ou fichier introuvable : vérifie que le token a bien accès à ce dépôt.',
    409: 'Le fichier a changé entre-temps. Réessaie.',
    422: 'GitHub a refusé la modification. Réessaie.',
  };
  const err = new GitHubError(messages[res.status] || `GitHub a répondu avec l’erreur ${res.status}.`);
  err.status = res.status;
  throw err;
}

function b64decodeUtf8(b64) {
  const bin = atob(String(b64).replace(/\s/g, ''));
  return new TextDecoder().decode(Uint8Array.from(bin, c => c.charCodeAt(0)));
}
function b64encodeUtf8(text) {
  let bin = '';
  new TextEncoder().encode(text).forEach(b => { bin += String.fromCharCode(b); });
  return btoa(bin);
}

function normalizeWatches(config) {
  const out = config && typeof config === 'object' ? { ...config } : {};
  out.searches = Array.isArray(out.searches) ? out.searches.filter(s => s && s.url) : [];
  if (out.notify_removed === undefined) out.notify_removed = false;
  if (out.max_pages === undefined) out.max_pages = 5;
  return out;
}

let links = { status: 'idle', config: null, error: null }; // idle | loading | ready | error

async function fetchWatches() {
  const info = repoInfo();
  const file = await githubRequest(`/contents/watches.json?ref=${encodeURIComponent(info ? info.branch : 'main')}`);
  let config;
  try {
    config = JSON.parse(b64decodeUtf8(file.content));
  } catch (e) {
    throw new GitHubError('watches.json n’est pas un JSON valide. Corrige-le sur GitHub.');
  }
  return { sha: file.sha, config: normalizeWatches(config) };
}

async function loadLinks() {
  if (links.status === 'loading') return;
  links = { ...links, status: 'loading', error: null };
  refreshWatchViews();
  try {
    const { config } = await fetchWatches();
    links = { status: 'ready', config, error: null };
  } catch (e) {
    links = { ...links, status: 'error', error: e.message };
  }
  refreshWatchViews();
}

/** Relit toujours la dernière version du fichier avant de l’écrire, pour ne rien écraser. */
async function updateWatches(mutate, message) {
  const { sha, config } = await fetchWatches();
  mutate(config);
  const info = repoInfo();
  await githubRequest('/contents/watches.json', {
    method: 'PUT',
    body: { message, content: b64encodeUtf8(JSON.stringify(config, null, 2) + '\n'), sha, branch: info.branch },
  });
  links = { status: 'ready', config, error: null };
}

async function triggerCheck(only) {
  const info = repoInfo();
  const body = { ref: info.branch };
  if (only) body.inputs = { only };
  try {
    await githubRequest('/actions/workflows/monitor.yml/dispatches', { method: 'POST', body });
    return { ok: true };
  } catch (e) {
    return { ok: false, error: e };
  }
}

function suggestName(url) {
  let u;
  try { u = new URL(url); } catch (e) { return ''; }
  let name = (u.searchParams.get('s') || '').trim();
  if (!name) {
    const seg = decodeURIComponent(u.pathname.split('/').filter(Boolean).pop() || '');
    name = seg.replace(/\.html?$/, '').replace(/^\d+-/, '').replace(/[-_]+/g, ' ').trim();
  }
  if (!name) return '';
  name = (name.charAt(0).toUpperCase() + name.slice(1))
    .replace(/\bi(phone|pad|mac)\b/gi, (m, p) => `i${p.charAt(0).toUpperCase()}${p.slice(1).toLowerCase()}`);
  const price = (u.searchParams.get('q') || '').match(/Prix-[^-]*-(\d+)-(\d+)/);
  if (price) name += ` (${price[1]}–${price[2]} €)`;
  return name;
}

const termsToText = terms => (Array.isArray(terms) ? terms.join(', ') : String(terms || ''));
const textToTerms = text => Array.from(new Set(String(text || '').split(',').map(t => t.trim().toLowerCase()).filter(Boolean)));
const sameTerms = (a, b) => JSON.stringify([...textToTerms(termsToText(a))].sort()) === JSON.stringify([...textToTerms(termsToText(b))].sort());

/** Magasins : on garde la casse saisie (« La Louvière »). */
const textToStores = text => {
  const seen = new Set();
  return String(text || '').split(',').map(t => t.trim()).filter(t => {
    const key = t.toLowerCase();
    if (!t || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
};

function filtersSummary(s) {
  const inc = textToTerms(termsToText(s.include));
  const exc = textToTerms(termsToText(s.exclude));
  const stores = textToStores(termsToText(s.stores));
  const parts = [];
  if (inc.length) parts.push(`mots obligatoires : ${inc.join(', ')}`);
  if (exc.length) parts.push(`mots exclus : ${exc.join(', ')}`);
  if (stores.length) parts.push(`magasins : ${stores.join(', ')}`);
  const text = parts.join(' ; ');
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : '';
}

function shortUrl(url) {
  try {
    const u = new URL(url);
    const params = Array.from(u.searchParams.entries())
      .filter(([k]) => !['controller', 'order', 'page', 'resultsPerPage'].includes(k))
      .map(([k, v]) => `${k}=${v}`);
    return u.hostname.replace(/^www\./, '') + decodeURIComponent(u.pathname) + (params.length ? ' ' + params.join(' ') : '');
  } catch (e) {
    return url;
  }
}

/* ---------- Annonces déjà vues (mémorisées sur ce téléphone) ---------- */

const SEEN_KEY = 'stock-veille:vues';
const itemKey = (url, id) => `${url}::${id}`;

function loadSeen() {
  try {
    const parsed = JSON.parse(localStorage.getItem(SEEN_KEY) || 'null');
    return parsed && Array.isArray(parsed.ids) ? new Set(parsed.ids) : null;
  } catch (e) {
    return null;
  }
}
let seenKeys = loadSeen();          // null : jamais initialisé sur ce téléphone
let greenThisVisit = new Set();     // annonces affichées en vert pendant la visite de l’onglet Veille

function allWatchKeys() {
  if (!watchState) return [];
  return watchSearches(watchState.state).flatMap(s => s.items.map(i => itemKey(s.url, i.id)));
}

function saveSeen(keys) {
  const current = new Set(allWatchKeys());
  const ids = [...keys].filter(k => current.has(k)); // on oublie les annonces disparues
  seenKeys = new Set(ids);
  try { localStorage.setItem(SEEN_KEY, JSON.stringify({ ids })); } catch (e) { /* rien */ }
}

/** Au tout premier chargement, les annonces existantes sont considérées comme déjà vues. */
function ensureSeenReady() {
  if (!seenKeys && watchState) saveSeen(allWatchKeys());
}

function unseenKeys() {
  if (!watchState || !seenKeys) return [];
  return allWatchKeys().filter(k => !seenKeys.has(k));
}

function updateWatchBadge() {
  const badge = $('#watch-badge');
  if (!badge) return;
  const count = currentView === 'watch' ? 0 : unseenKeys().length;
  badge.hidden = !count;
  badge.textContent = count > 99 ? '99+' : String(count);
}

/* ---------- Navigation ---------- */

let currentView = 'home';
let stockFilter = 'all';
let stockQuery = '';

function show(view) {
  if (currentView === 'watch' && view !== 'watch') greenThisVisit = new Set(); // vues pour de bon en quittant l’onglet
  currentView = TITLES[view] ? view : 'home';
  $$('.view').forEach(v => { v.hidden = v.id !== `view-${currentView}`; });
  $$('.tabbar [data-view]').forEach(b => {
    const active = b.dataset.view === currentView;
    b.classList.toggle('active', active);
    if (active) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current');
  });
  $('#view-title').textContent = TITLES[currentView];
  $('#fab').hidden = currentView !== 'stock';
  document.title = `${TITLES[currentView]} · Stock & Veille`;
  try { history.replaceState(null, '', `#${currentView}`); } catch (e) { /* rien */ }
  render();
  window.scrollTo(0, 0);
  if (currentView === 'watch' && stateUrl() && watchIsStale()) loadWatch();
  if (currentView === 'watch' && getToken() && repoInfo() && links.status === 'idle') loadLinks();
}

function render() {
  const views = { home: renderHome, watch: renderWatch, stock: renderStock, pending: renderPending, settings: renderSettings };
  views[currentView]();
  updateWatchBadge();
}

/* ---------- Vue : tableau de bord ---------- */

function barChart(months, cur) {
  const W = 336;
  const H = 150;
  const top = 22;
  const plotH = H - top - 24;
  const maxPos = Math.max(0, ...months.map(m => m.value));
  const maxNeg = Math.max(0, ...months.map(m => -m.value));
  const range = maxPos + maxNeg || 1;
  const zeroY = top + plotH * (maxPos / range);
  const col = W / months.length;
  const bw = Math.min(30, col * 0.55);
  const last = months.length - 1;
  const parts = months.map((m, i) => {
    const h = (plotH * Math.abs(m.value)) / range;
    const x = i * col + (col - bw) / 2;
    const y = m.value >= 0 ? zeroY - h : zeroY;
    const cls = m.value < 0 ? 'bar neg' : i === last ? 'bar current' : 'bar';
    const valY = m.value >= 0 ? y - 6 : y + h + 12;
    const value = m.value
      ? `<text class="val" x="${x + bw / 2}" y="${valY}" text-anchor="middle">${esc(shortMoney(m.value, cur))}</text>`
      : '';
    return `<rect class="${cls}" x="${x}" y="${y}" width="${bw}" height="${m.value ? Math.max(h, 2) : 0}" rx="3"/>${value}`
      + `<text x="${x + bw / 2}" y="${H - 6}" text-anchor="middle">${esc(m.label)}</text>`;
  });
  return `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="Bénéfice par mois sur les six derniers mois">`
    + `<line class="zero" x1="0" x2="${W}" y1="${zeroY}" y2="${zeroY}"/>${parts.join('')}</svg>`;
}

function eventRow(ev) {
  const i = ev.item;
  const tag = ev.kind === 'new'
    ? `<span class="tag ${ev.unseen ? 'fresh' : 'new'}">Nouveau</span>`
    : `<span class="tag ${ev.kind}">${fmtSigned(i.delta, 'EUR')}</span>`;
  return `<li><a href="${safeUrl(i.url)}" target="_blank" rel="noopener">`
    + `<span class="ev-name">${esc(i.name)}</span><span class="ev-price">${fmtMoney(i.price, 'EUR')}</span>${tag}</a></li>`;
}

function homeWatchHTML() {
  const head = '<div class="panel-head"><h2>Veille</h2><button class="link" data-go="watch">Tout voir</button></div>';
  if (!stateUrl()) {
    return `${head}<p class="empty-line">Les annonces surveillées s’afficheront ici une fois l’application hébergée sur GitHub Pages.</p>`;
  }
  if (!watchState) {
    const msg = watchLoading ? 'Chargement des annonces…' : (watchError || 'Aucune donnée pour le moment.');
    return `${head}<p class="empty-line">${esc(msg)}</p>`;
  }
  const searches = watchSearches(watchState.state);
  const all = searches.flatMap(s => s.items);
  const unseen = new Set(unseenKeys());
  searches.forEach(s => s.items.forEach(i => { i.unseen = unseen.has(itemKey(s.url, i.id)); }));
  const priced = all.filter(i => i.price != null);
  const cheapest = priced.length ? Math.min(...priced.map(i => i.price)) : null;
  const events = [];
  all.forEach(i => {
    if (i.isNew || i.unseen) events.push({ date: i.firstSeen, kind: 'new', item: i, unseen: i.unseen });
    if (i.delta && daysSince(i.lastChange) <= RECENT_CHANGE_DAYS) {
      events.push({ date: i.lastChange, kind: i.delta < 0 ? 'down' : 'up', item: i });
    }
  });
  events.sort((a, b) => String(b.date).localeCompare(String(a.date)));
  const s = all.length > 1 ? 's' : '';
  return `${head}
    <p class="watch-summary">${all.length} annonce${s} suivie${s}${cheapest != null ? `, la moins chère à <strong>${fmtMoney(cheapest, 'EUR')}</strong>` : ''}.</p>
    ${unseen.size ? `<button class="fresh-line" data-go="watch">${plural(unseen.size, 'nouvelle annonce', 'nouvelles annonces')} pas encore ${unseen.size > 1 ? 'vues' : 'vue'}</button>` : ''}
    ${searches.some(x => x.failing) ? '<p class="warn-line">Le site n’a pas pu être lu lors des derniers passages du script.</p>' : ''}
    ${events.length
      ? `<ul class="events">${events.slice(0, 4).map(eventRow).join('')}</ul>`
      : `<p class="empty-line">Aucun changement ces ${RECENT_CHANGE_DAYS} derniers jours.</p>`}`;
}

function renderHome() {
  const s = stats();
  const cur = data.settings.currency;
  const months = monthlyProfit();
  const noSales = months.every(m => !m.value);
  $('#view-home').innerHTML = `
    ${needsBackupReminder() ? `<button class="notice" data-go="settings">Pense à exporter une sauvegarde de tes données : ${lastExportText()}.</button>` : ''}
    <section class="hero">
      <p class="hero-label">Bénéfice réalisé</p>
      <p class="hero-figure ${s.profitTotal < 0 ? 'neg' : ''}">${fmtMoney(s.profitTotal, cur)}</p>
      <p class="hero-sub">Ce mois-ci : <strong>${fmtSigned(s.profitMonth, cur)}</strong> sur ${plural(s.salesMonth, 'vente')}</p>
    </section>

    <section class="ledger" aria-label="Produits par statut">
      <button class="ledger-row" data-go="stock" data-filter="stock">
        <span class="dot st-stock"></span>
        <span class="ledger-name">En stock<small>${plural(s.by.stock.length, 'produit')}</small></span>
        <span class="ledger-amount">${fmtMoney(s.stockValue, cur)}<small>valeur d’achat</small></span>
      </button>
      <button class="ledger-row" data-go="stock" data-filter="sent">
        <span class="dot st-sent"></span>
        <span class="ledger-name">Envoyés<small>${plural(s.by.sent.length, 'produit')}</small></span>
        <span class="ledger-amount">${fmtMoney(s.sentExpected, cur)}<small>à encaisser</small></span>
      </button>
      <button class="ledger-row" data-go="stock" data-filter="sold">
        <span class="dot st-sold"></span>
        <span class="ledger-name">Vendus<small>${plural(s.by.sold.length, 'produit')}</small></span>
        <span class="ledger-amount">${fmtMoney(s.soldRevenue, cur)}<small>de ventes</small></span>
      </button>
    </section>

    <section class="panel">
      <h2>On te doit</h2>
      <div class="owed-grid">
        <button data-go="pending"><span class="owed-figure">${fmtMoney(data.pending.DZD, 'DZD')}</span><small>en dinars</small></button>
        <button data-go="pending"><span class="owed-figure">${fmtMoney(data.pending.EUR, 'EUR')}</span><small>en euros</small></button>
      </div>
    </section>

    <section class="panel">
      <h2>Bénéfice par mois</h2>
      ${barChart(months, cur)}
      ${noSales ? '<p class="empty-line">Aucune vente sur les six derniers mois. Les produits passés en « Vendu » apparaîtront ici.</p>' : ''}
    </section>

    <section class="panel">${homeWatchHTML()}</section>`;
}

/* ---------- Vue : veille ---------- */

const PIN_ICON = '<svg class="pin" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 22s7-6.2 7-12a7 7 0 1 0-14 0c0 5.8 7 12 7 12z" fill="currentColor"/><circle cx="12" cy="10" r="2.6" fill="var(--surface)"/></svg>';

function watchRow(i, hasStores, unseen) {
  const tags = [];
  if (unseen) tags.push('<span class="tag fresh">Nouveau</span>');
  if (i.delta) tags.push(`<span class="tag ${i.delta < 0 ? 'down' : 'up'}">${fmtSigned(i.delta, 'EUR')}</span>`);
  const meta = [];
  if (i.prev != null) meta.push(`avant ${fmtMoney(i.prev, 'EUR')}, changé le ${fmtDate(i.lastChange)}`);
  if (i.firstSeen) meta.push(`en ligne depuis le ${fmtDate(i.firstSeen)}`);
  return `<li class="${unseen ? 'unseen' : ''}"><a class="watch-item" href="${safeUrl(i.url)}" target="_blank" rel="noopener">
    <span class="wi-name">${esc(i.name)}</span>
    <span class="wi-price">${fmtMoney(i.price, 'EUR')}</span>
    <span class="wi-meta">${tags.join('')}${i.location
      ? `<span class="loc">${PIN_ICON}${esc(i.location)}</span>` : ''}<span>${esc(meta.join(' ; '))}</span></span>
  </a></li>`;
}

function resultCount(url) {
  const entry = watchState && watchState.state && watchState.state.searches && watchState.state.searches[url];
  return entry && entry.products ? Object.keys(entry.products).length : null;
}

function linksPanelHTML() {
  if (!repoInfo()) return '';
  const head = (count, withButton) => `<div class="panel-head"><h2>Liens surveillés${count != null ? ` (${count})` : ''}</h2>`
    + `${withButton ? '<button class="btn small primary" id="btn-link-add">Ajouter</button>' : ''}</div>`;
  if (!getToken()) {
    return `<section class="panel">${head(null, false)}
      <p class="hint">Pour ajouter ou retirer des liens depuis l’app, connecte ton dépôt GitHub dans les réglages.</p>
      <button class="btn" data-go="settings">Connecter GitHub</button></section>`;
  }
  if (!links.config) {
    const body = links.status === 'error'
      ? `<p class="warn-line">${esc(links.error)}</p><button class="btn small" id="btn-links-retry">Réessayer</button>`
      : '<p class="empty-line">Chargement des liens…</p>';
    return `<section class="panel">${head(null, false)}${body}</section>`;
  }
  const cfg = links.config;
  return `<section class="panel">${head(cfg.searches.length, true)}
    ${links.error ? `<p class="warn-line">${esc(links.error)}</p>` : ''}
    <ul class="link-list">${cfg.searches.map(s => `<li class="link-row">
      <button class="link-item" data-link="${esc(s.url)}">
        <span class="li-name">${esc(s.name || shortUrl(s.url))}${resultCount(s.url) != null ? ` <span class="count">(${resultCount(s.url)})</span>` : ''}</span><span class="li-url">${esc(shortUrl(s.url))}</span>
        ${filtersSummary(s) ? `<span class="li-filters">${esc(filtersSummary(s))}</span>` : '<span class="li-filters none">Aucun filtre</span>'}
      </button>
      <span class="link-side">
        ${statusBadgeHTML(s.url)}
        <button class="icon-btn refresh-btn" data-refresh-link="${esc(s.url)}" aria-label="Vérifier ce lien maintenant"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 4v7h-7"/></svg></button>
      </span>
    </li>`).join('')}</ul>
    <label class="switch compact"><input type="checkbox" id="notify-removed" ${cfg.notify_removed ? 'checked' : ''}>
      <span class="track"></span><span>Prévenir quand une annonce disparaît</span></label>
  </section>`;
}

function renderWatch() {
  const el = $('#view-watch');
  if (!stateUrl()) {
    el.innerHTML = `<div class="empty">
      <h2>Veille non configurée</h2>
      <p>Hébergée sur GitHub Pages, l’application trouve les annonces toute seule. Sinon, indique l’adresse de state.json dans les réglages.</p>
      <button class="btn primary" data-go="settings">Ouvrir les réglages</button>
    </div>`;
    return;
  }
  let status = '';
  if (watchLoading) status = 'Chargement…';
  else if (watchState) {
    status = `Chargé ${relTime(watchState.fetchedAt)}`;
    if (watchState.status && watchState.status.updated_at) status += `. Dernier passage du script : ${shortWhen(watchState.status.updated_at)}`;
    else if (watchState.lastChange) status += `. Dernier changement détecté le ${fmtDateTime(watchState.lastChange)}`;
  }
  const parts = [`<div class="watch-bar"><p>${esc(status)}</p>
    <span class="watch-actions">
      ${getToken() && repoInfo() ? '<button class="btn small" id="btn-check-now">Vérifier maintenant</button>' : ''}
      <button class="btn small" id="btn-refresh" ${watchLoading ? 'disabled' : ''}>Actualiser</button>
    </span></div>`];
  if (watchError) parts.push(`<p class="warn-line">${esc(watchError)}</p>`);
  parts.push(linksPanelHTML());
  if (watchState) {
    // Les annonces jamais vues s’affichent en vert pendant cette visite, puis sont mémorisées comme vues.
    ensureSeenReady();
    const fresh = unseenKeys();
    fresh.forEach(k => greenThisVisit.add(k));
    if (fresh.length) saveSeen(new Set([...seenKeys, ...fresh]));
    const searches = watchSearches(watchState.state);
    if (!searches.length) parts.push('<p class="empty-line">Aucune recherche dans state.json pour l’instant.</p>');
    searches.forEach(s => {
      const newCount = s.items.filter(i => greenThisVisit.has(itemKey(s.url, i.id))).length;
      parts.push(`<section class="panel">
        <div class="panel-head search-head"><h2 class="search-title">${esc(s.name)} <span class="count">(${s.items.length})</span></h2>
          ${newCount ? `<span class="fresh-pill">${plural(newCount, 'nouvelle', 'nouvelles')}</span>` : ''}
          <span class="search-actions">${statusBadgeHTML(s.url)}
            <a class="link" href="${safeUrl(s.url)}" target="_blank" rel="noopener">Ouvrir le site</a></span></div>
        ${s.failing ? '<p class="warn-line">Le site n’a pas pu être lu lors des derniers passages du script.</p>' : ''}
        ${s.items.length
          ? `<ul class="watch-list">${s.items.map(i => watchRow(i, s.hasStores, greenThisVisit.has(itemKey(s.url, i.id)))).join('')}</ul>`
          : '<p class="empty-line">Aucune annonce dans cette recherche pour le moment.</p>'}
      </section>`);
    });
  }
  el.innerHTML = parts.join('');
}

/* ---------- Formulaire lien surveillé ---------- */

const linkDialog = $('#link-dialog');
const linkForm = $('#link-form');
let editingLink = null;
let linkNameAuto = true;

function openLink(url) {
  if (!links.config) return;
  const existing = url ? links.config.searches.find(s => s.url === url) : null;
  editingLink = existing ? existing.url : null;
  linkForm.reset();
  setFormError(linkForm, '');
  linkForm.elements.url.value = existing ? existing.url : '';
  linkForm.elements.name.value = existing ? existing.name || '' : '';
  linkForm.elements.include.value = existing ? termsToText(existing.include) : '';
  linkForm.elements.exclude.value = existing ? termsToText(existing.exclude) : '';
  linkForm.elements.stores.value = existing ? termsToText(existing.stores) : '';
  linkNameAuto = !existing;
  $('#link-title').textContent = existing ? 'Modifier le lien' : 'Ajouter un lien';
  $('#link-submit').textContent = existing ? 'Enregistrer' : 'Ajouter';
  $('#btn-link-delete').hidden = !existing;
  linkDialog.showModal();
}

function setLinkBusy(busy) {
  $$('button', linkForm).forEach(b => { b.disabled = busy; });
}

async function submitLink(e) {
  e.preventDefault();
  const f = linkForm.elements;
  const url = f.url.value.trim();
  let parsed = null;
  try { parsed = new URL(url); } catch (err) { parsed = null; }
  if (!parsed || !/^https?:$/.test(parsed.protocol)) {
    setFormError(linkForm, 'Colle un lien complet, qui commence par https://');
    f.url.focus();
    return;
  }
  if (!/(^|\.)cashconverters\./i.test(parsed.hostname)
    && !confirm('Ce lien n’est pas sur Cash Converters : le script risque de ne pas savoir le lire. L’ajouter quand même ?')) return;
  const name = f.name.value.trim() || suggestName(url) || parsed.hostname;
  const include = textToTerms(f.include.value);
  const exclude = textToTerms(f.exclude.value);
  const stores = textToStores(f.stores.value);
  const conflict = include.find(t => exclude.includes(t));
  if (conflict) {
    setFormError(linkForm, `« ${conflict} » ne peut pas être à la fois obligatoire et exclu.`);
    return;
  }
  const original = editingLink;
  const before = original ? links.config.searches.find(s => s.url === original) : null;
  const filtersChanged = !before || !sameTerms(before.include, include) || !sameTerms(before.exclude, exclude)
    || !sameTerms(before.stores, stores);
  setFormError(linkForm, '');
  setLinkBusy(true);
  try {
    await updateWatches(cfg => {
      if (cfg.searches.some(s => s.url === url && s.url !== original)) throw new GitHubError('Ce lien est déjà surveillé.');
      if (original) {
        const item = cfg.searches.find(s => s.url === original);
        if (!item) throw new GitHubError('Ce lien a été retiré entre-temps. Ferme et réessaie.');
        item.url = url;
        item.name = name;
        item.include = include;
        item.exclude = exclude;
        item.stores = stores;
      } else {
        cfg.searches.push({ name, url, include, exclude, stores });
      }
    }, original ? `Modifie le lien « ${name} »` : `Ajoute le lien « ${name} »`);
    linkDialog.close();
    refreshWatchViews();
    if (original === url && !filtersChanged) {
      toast('Nom du lien modifié.');
    } else {
      const check = await triggerCheck();
      toast(check.ok
        ? 'Lien enregistré. Vérification lancée : la liste se mettra à jour d’ici une à deux minutes.'
        : 'Lien enregistré. Il sera vérifié au prochain passage du script.');
      if (check.ok) scheduleRefresh();
    }
  } catch (err) {
    setFormError(linkForm, err.message || 'L’enregistrement a échoué. Réessaie.');
  } finally {
    setLinkBusy(false);
  }
}

async function deleteLink() {
  if (!editingLink) return;
  if (!confirm('Arrêter de surveiller ce lien ?')) return;
  const target = editingLink;
  setLinkBusy(true);
  try {
    await updateWatches(cfg => {
      cfg.searches = cfg.searches.filter(s => s.url !== target);
      if (!cfg.searches.length) {
        throw new GitHubError('Garde au moins un lien : le script a besoin d’au moins une recherche pour fonctionner.');
      }
    }, 'Retire un lien surveillé');
    linkDialog.close();
    refreshWatchViews();
    toast('Lien retiré.');
  } catch (err) {
    setFormError(linkForm, err.message || 'Le retrait a échoué. Réessaie.');
  } finally {
    setLinkBusy(false);
  }
}

async function setNotifyRemoved(checked) {
  try {
    await updateWatches(cfg => { cfg.notify_removed = checked; },
      checked ? 'Active les alertes de retrait' : 'Désactive les alertes de retrait');
    toast(checked ? 'Tu seras prévenu quand une annonce disparaît.' : 'Alertes de retrait désactivées.');
  } catch (err) {
    toast(err.message || 'La modification a échoué.');
  }
  refreshWatchViews();
}

/** Recharge les résultats après une vérification lancée depuis l’app (le temps que GitHub la termine). */
let refreshTimers = [];
function scheduleRefresh() {
  refreshTimers.forEach(clearTimeout);
  refreshTimers = [60000, 100000, 150000].map(delay => setTimeout(() => { loadWatch(); }, delay));
}

async function refreshLink(url) {
  if (!getToken()) {
    toast('Connecte GitHub dans les réglages pour lancer une vérification depuis l’app.');
    return;
  }
  const search = links.config && links.config.searches.find(x => x.url === url);
  const label = (search && search.name) || 'ce lien';
  $$(`[data-refresh-link]`).forEach(b => { if (b.dataset.refreshLink === url) b.disabled = true; });
  const check = await triggerCheck(url);
  if (check.ok) {
    toast(`Vérification de « ${label} » lancée. Résultat dans une à deux minutes.`);
    scheduleRefresh();
  } else if (check.error && check.error.status === 422) {
    toast('Ton fichier monitor.yml n’est pas à jour : remplace-le pour pouvoir vérifier un seul lien.');
  } else if (check.error && check.error.status === 403) {
    toast('Le token n’a pas la permission « Actions » en lecture et écriture.');
  } else {
    toast((check.error && check.error.message) || 'Impossible de lancer la vérification.');
  }
  setTimeout(() => {
    $$(`[data-refresh-link]`).forEach(b => { if (b.dataset.refreshLink === url) b.disabled = false; });
  }, 3000);
}

const historyDialog = $('#history-dialog');
const TRIGGER_LABEL = { auto: 'Automatique', manuel: 'Manuel', 'lien seul': 'Ce lien seul', local: 'Test local' };

function historyRow(r) {
  let detail;
  if (!r.ok) {
    detail = `<span class="neg">${esc(r.error || 'Échec de la vérification')}</span>`;
  } else {
    const parts = [`${plural(r.kept || 0, 'annonce gardée', 'annonces gardées')} sur ${plural(r.read || 0, 'lue', 'lues')}`];
    if (r.event === 'démarrage') parts.push('démarrage de la surveillance');
    else if (r.event === 'filtres') parts.push('filtres mis à jour');
    else {
      const changes = [];
      if (r.new) changes.push(plural(r.new, 'nouvelle annonce', 'nouvelles annonces'));
      if (r.price) changes.push(plural(r.price, 'prix modifié', 'prix modifiés'));
      if (r.removed) changes.push(plural(r.removed, 'annonce retirée', 'annonces retirées'));
      parts.push(changes.length ? changes.join(', ') : 'aucun changement');
    }
    detail = esc(parts.join(', '));
  }
  return `<li class="history-row"><span class="sdot s-${r.ok ? 'green' : 'red'}"></span>
    <span class="hr-main"><span class="hr-head"><strong>${esc(fmtDateTime(r.at))}</strong>
      <span class="hr-count">${r.ok ? `(${r.kept || 0})` : '(—)'}</span>
      <span class="hr-trig">${esc(TRIGGER_LABEL[r.trigger] || r.trigger || '')}</span></span>
      <span class="hr-detail">${detail}</span></span></li>`;
}

function openHistory(url) {
  const doc = watchState && watchState.status;
  const entry = doc && doc.searches && doc.searches[url];
  const search = links.config && links.config.searches.find(x => x.url === url);
  const runs = (entry && entry.runs) || [];
  const st = linkStatus(runs, doc && doc.quiet_hours, doc && doc.interval_minutes);
  const count = resultCount(url);
  $('#history-title').textContent = `${(entry && entry.name) || (search && search.name) || 'Historique'}${count != null ? ` (${count})` : ''}`;
  $('#history-summary').innerHTML = `<span class="status-badge static s-${st.color}"><span class="sdot"></span>${esc(st.title)}</span>`;
  $('#history-list').innerHTML = runs.length
    ? runs.slice().reverse().map(historyRow).join('')
    : '<li class="empty-line">Aucun passage enregistré pour l’instant.</li>';
  $('#history-refresh').dataset.refreshLink = url;
  $('#history-refresh').hidden = !getToken();
  historyDialog.showModal();
}

async function checkNow() {
  const btn = $('#btn-check-now');
  if (btn) btn.disabled = true;
  const check = await triggerCheck();
  if (check.ok) scheduleRefresh();
  toast(check.ok
    ? 'Vérification lancée. La liste se mettra à jour d’ici une à deux minutes.'
    : check.error && check.error.status === 403
      ? 'Le token n’a pas la permission « Actions » en lecture et écriture.'
      : (check.error && check.error.message) || 'Impossible de lancer la vérification.');
  if (btn) btn.disabled = false;
}

/* ---------- Vue : stock ---------- */

function barcode(text) {
  let x = 0;
  const bars = [];
  for (const ch of text.toUpperCase()) {
    const c = ch.charCodeAt(0);
    for (let i = 0; i < 4; i++) {
      const w = 1 + ((c >> i) & 1) + ((c >> (i + 3)) & 1);
      if (i % 2 === 0) bars.push(`<rect x="${x}" width="${w}" height="20"/>`);
      x += w;
    }
    x += 1;
  }
  return `<svg class="barcode" viewBox="0 0 ${Math.max(x, 1)} 20" preserveAspectRatio="none" aria-hidden="true">${bars.join('')}</svg>`;
}

function productCard(p) {
  const cur = data.settings.currency;
  const pr = profit(p);
  const photos = p.photos || [];
  const thumb = photos.length
    ? `<span class="thumb-holder label-thumb" data-viewer-product="${esc(p.id)}" role="img" aria-label="Voir les photos">
        <img data-photo="${esc(photos[0])}" alt="">${photos.length > 1 ? `<span class="thumb-count">${photos.length}</span>` : ''}</span>`
    : '';
  const serial = p.serial
    ? `<span class="serial">${barcode(p.serial)}<span class="serial-text">${esc(p.serial)}</span></span>`
    : '<span class="serial missing">Numéro de série à renseigner</span>';
  return `<button class="label st-${p.status}" data-edit="${esc(p.id)}">
    <span class="label-top">
      ${thumb}<span class="label-name">${esc(p.name || 'Sans nom')}</span>
      <span class="status-tab">${STATUS_LABEL[p.status]}</span>
    </span>
    ${serial}
    <span class="label-flags">
      ${p.storage ? `<span class="flag ok">${esc(p.storage)} Go</span>` : ''}
      ${p.battery != null ? `<span class="flag ${p.battery < 80 ? 'warn' : 'ok'}">Batterie ${esc(p.battery)} %</span>` : ''}
      ${p.cycles != null ? `<span class="flag ok">${esc(p.cycles)} cycle${p.cycles > 1 ? 's' : ''}</span>` : ''}
      <span class="flag ${p.cracked ? 'warn' : 'ok'}">${p.cracked ? 'Fissuré' : 'Non fissuré'}</span>
      <span class="flag ${p.snapLocked ? 'warn' : 'ok'}">${p.snapLocked ? 'Bloqué snap' : 'Non bloqué snap'}</span>
      <span class="flag ${p.box ? 'ok' : ''}">${p.box ? 'Avec boîte' : 'Sans boîte'}</span>
    </span>
    <span class="label-money">
      <span><small>Achat</small>${fmtMoney(p.buyPrice, cur)}</span>
      <span><small>Vente</small>${fmtMoney(p.sellPrice, cur)}</span>
      <span class="${pr == null ? '' : pr < 0 ? 'neg' : 'pos'}"><small>Bénéfice</small>${pr == null ? '—' : fmtSigned(pr, cur)}</span>
    </span>
  </button>`;
}

function renderStock() {
  const counts = { all: data.products.length, stock: 0, sent: 0, sold: 0 };
  data.products.forEach(p => { counts[p.status] += 1; });
  const chips = [['all', 'Tous'], ['stock', 'En stock'], ['sent', 'Envoyés'], ['sold', 'Vendus']]
    .map(([k, label]) => `<button class="chip ${stockFilter === k ? 'on' : ''}" data-filter-chip="${k}" aria-pressed="${stockFilter === k}">${label}<span>${counts[k]}</span></button>`)
    .join('');
  $('#view-stock').innerHTML = `
    <input type="search" class="search-input" id="stock-search" placeholder="Chercher un modèle ou un numéro de série"
      value="${esc(stockQuery)}" autocomplete="off" aria-label="Chercher dans le stock">
    <div class="chips">${chips}</div>
    <div id="stock-list"></div>`;
  renderStockList();
}

function renderStockList() {
  const box = $('#stock-list');
  if (!box) return;
  const cur = data.settings.currency;
  const q = stockQuery.trim().toLowerCase();
  const list = data.products
    .filter(p => stockFilter === 'all' || p.status === stockFilter)
    .filter(p => !q || [p.name, p.serial, p.notes, p.storage ? `${p.storage} go` : ''].some(v => String(v || '').toLowerCase().includes(q)))
    .sort((a, b) => String(b.updatedAt || '').localeCompare(String(a.updatedAt || '')));

  if (!list.length) {
    let msg = 'Ton stock est vide. Ajoute ton premier produit avec le bouton +.';
    if (q) msg = `Aucun produit ne correspond à « ${esc(stockQuery.trim())} ».`;
    else if (data.products.length) msg = `Aucun produit « ${STATUS_LABEL[stockFilter] || ''} » pour l’instant.`;
    box.innerHTML = `<p class="totals">${msg}</p>`;
    return;
  }
  const withProfit = list.filter(p => profit(p) != null);
  const totalProfit = sumBy(withProfit, profit);
  box.innerHTML = `
    <p class="totals">${plural(list.length, 'produit')} : achat ${fmtMoney(sumBy(list, p => p.buyPrice), cur)},
      vente ${fmtMoney(sumBy(list, p => p.sellPrice), cur)}${withProfit.length
        ? `, bénéfice <strong class="${totalProfit < 0 ? 'neg' : 'pos'}">${fmtSigned(totalProfit, cur)}</strong>` : ''}</p>
    <div class="labels">${list.map(productCard).join('')}</div>`;
  hydratePhotos(box);
}

/* ---------- Formulaire produit ---------- */

const productDialog = $('#product-dialog');
const productForm = $('#product-form');
let editingId = null;
let formPhotos = [];               // photos affichées dans le formulaire
const addedInForm = new Set();     // ajoutées pendant cette modification (supprimées si on annule)
const removedInForm = new Set();   // retirées pendant cette modification (supprimées à l’enregistrement)
let productSaved = false;

function renderPhotoStrip() {
  const strip = $('#photo-strip');
  strip.innerHTML = formPhotos.map((id, i) => `<span class="thumb-holder">
      <img data-photo="${esc(id)}" data-viewer-index="${i}" alt="Photo ${i + 1}">
      <button type="button" class="thumb-remove" data-remove-photo="${esc(id)}" aria-label="Retirer la photo ${i + 1}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg></button>
    </span>`).join('');
  $('#photo-add').hidden = formPhotos.length >= MAX_PHOTOS;
  hydratePhotos(strip);
}

async function addPhotos(fileList) {
  const files = Array.from(fileList || []);
  const room = MAX_PHOTOS - formPhotos.length;
  if (files.length > room) setFormError(productForm, `${MAX_PHOTOS} photos au maximum par produit.`);
  const button = $('#photo-add');
  button.classList.add('busy');
  $('#photo-add-label').textContent = 'Ajout en cours…';
  for (const file of files.slice(0, Math.max(room, 0))) {
    try {
      const blob = await compressImage(file);
      const id = uid();
      await putPhoto(id, blob);
      formPhotos.push(id);
      addedInForm.add(id);
      renderPhotoStrip();
    } catch (e) {
      setFormError(productForm, 'Cette photo n’a pas pu être ajoutée. Choisis une photo au format JPEG ou PNG.');
    }
  }
  button.classList.remove('busy');
  $('#photo-add-label').textContent = 'Ajouter une photo';
}

function removeFormPhoto(id) {
  formPhotos = formPhotos.filter(x => x !== id);
  if (addedInForm.has(id)) {
    addedInForm.delete(id);
    deletePhotos([id]);
    forgetPhotoUrls([id]);
  } else {
    removedInForm.add(id);
  }
  renderPhotoStrip();
}

function setFormError(form, msg) {
  const el = $('.form-error', form);
  el.textContent = msg || '';
  el.hidden = !msg;
}

function openProduct(id) {
  const p = id ? data.products.find(x => x.id === id) : null;
  editingId = p ? p.id : null;
  const f = productForm.elements;
  productForm.reset();
  setFormError(productForm, '');
  $('#product-dialog-title').textContent = p ? 'Modifier le produit' : 'Nouveau produit';
  $$('.cur-sym', productForm).forEach(el => { el.textContent = curSymbol(data.settings.currency); });
  f.name.value = p ? p.name || '' : '';
  f.serial.value = p ? p.serial || '' : '';
  f.snapLocked.checked = Boolean(p && p.snapLocked);
  f.box.checked = Boolean(p && p.box);
  f.cracked.checked = Boolean(p && p.cracked);
  f.storage.value = p && p.storage ? String(p.storage) : '';
  f.battery.value = p && p.battery != null ? String(p.battery) : '';
  f.cycles.value = p && p.cycles != null ? String(p.cycles) : '';
  f.status.value = p ? p.status : (STATUS_LABEL[stockFilter] ? stockFilter : 'stock');
  f.buyPrice.value = numToInput(p && p.buyPrice);
  f.sellPrice.value = numToInput(p && p.sellPrice);
  f.fees.value = numToInput(p && p.fees);
  f.buyDate.value = p ? p.buyDate || '' : todayISO();
  f.soldDate.value = p ? p.soldDate || '' : '';
  f.notes.value = p ? p.notes || '' : '';
  if (f.status.value === 'sold' && !f.soldDate.value) f.soldDate.value = todayISO();
  $('#btn-delete').hidden = !p;
  formPhotos = p ? [...(p.photos || [])] : [];
  addedInForm.clear();
  removedInForm.clear();
  productSaved = false;
  renderPhotoStrip();
  updateProductForm();
  productDialog.showModal();
}

function updateProductForm() {
  const f = productForm.elements;
  $('#sold-date-field').hidden = f.status.value !== 'sold';
  const buy = parseAmount(f.buyPrice.value);
  const sell = parseAmount(f.sellPrice.value);
  const fees = parseAmount(f.fees.value);
  const preview = $('#profit-preview');
  const valid = v => v != null && !Number.isNaN(v);
  if (valid(buy) && valid(sell) && !Number.isNaN(fees)) {
    const pr = round2(sell - buy - (fees || 0));
    preview.textContent = `Bénéfice : ${fmtSigned(pr, data.settings.currency)}`;
    preview.className = `profit-preview ${pr < 0 ? 'neg' : 'pos'}`;
  } else {
    preview.textContent = 'Le bénéfice s’affiche dès que les prix d’achat et de vente sont remplis.';
    preview.className = 'profit-preview';
  }
}

function submitProduct(e) {
  e.preventDefault();
  const f = productForm.elements;
  const name = f.name.value.trim();
  if (!name) {
    setFormError(productForm, 'Indique le modèle du produit.');
    f.name.focus();
    return;
  }
  const amounts = {};
  for (const [key, label] of [['buyPrice', 'prix d’achat'], ['sellPrice', 'prix de vente'], ['fees', 'frais']]) {
    const v = parseAmount(f[key].value);
    if (Number.isNaN(v)) {
      setFormError(productForm, `Le ${label} n’est pas un montant valide : utilise des chiffres et une virgule.`);
      f[key].focus();
      return;
    }
    amounts[key] = v;
  }
  const batteryText = f.battery.value.trim().replace(/\s*%$/, '');
  const battery = batteryText === '' ? null : Number(batteryText);
  if (batteryText !== '' && (!/^\d{1,3}$/.test(batteryText) || battery > 100)) {
    setFormError(productForm, 'La batterie doit être un nombre entre 0 et 100.');
    f.battery.focus();
    return;
  }
  const cyclesText = f.cycles.value.replace(/[\s\u00a0\u202f]/g, '');
  if (cyclesText !== '' && !/^\d{1,5}$/.test(cyclesText)) {
    setFormError(productForm, 'Le nombre de cycles doit être un nombre entier, par exemple 312.');
    f.cycles.focus();
    return;
  }
  const cycles = cyclesText === '' ? null : Number(cyclesText);
  const serial = f.serial.value.trim().toUpperCase();
  const duplicate = serial && data.products.some(x => x.serial === serial && x.id !== editingId);
  if (duplicate && !confirm('Ce numéro de série existe déjà dans ton stock. Enregistrer quand même ?')) return;

  const now = new Date().toISOString();
  const status = f.status.value;
  const record = {
    name,
    serial,
    snapLocked: f.snapLocked.checked,
    box: f.box.checked,
    cracked: f.cracked.checked,
    storage: f.storage.value || null,
    battery,
    cycles,
    status,
    ...amounts,
    buyDate: f.buyDate.value || null,
    soldDate: status === 'sold' ? f.soldDate.value || todayISO() : null,
    notes: f.notes.value.trim(),
    photos: [...formPhotos],
    updatedAt: now,
  };
  const existing = editingId && data.products.find(x => x.id === editingId);
  if (existing) Object.assign(existing, record);
  else data.products.push({ id: uid(), createdAt: now, ...record });
  if (!save()) return;
  productSaved = true;
  deletePhotos([...removedInForm]);
  forgetPhotoUrls([...removedInForm]);
  addedInForm.clear();
  productDialog.close();
  render();
  toast(existing ? 'Produit modifié.' : 'Produit ajouté.');
}

function deleteProduct() {
  if (!editingId) return;
  if (!confirm('Supprimer ce produit ? Cette action est définitive.')) return;
  const removed = data.products.find(x => x.id === editingId);
  const photoIds = [...((removed && removed.photos) || []), ...addedInForm];
  data.products = data.products.filter(x => x.id !== editingId);
  save();
  deletePhotos(photoIds);
  forgetPhotoUrls(photoIds);
  addedInForm.clear();
  productDialog.close();
  render();
  toast('Produit supprimé.');
}

/* ---------- Visionneuse de photos ---------- */

const viewerDialog = $('#photo-viewer');
let viewerList = [];
let viewerIndex = 0;

function openViewer(ids, index = 0) {
  if (!ids || !ids.length) return;
  viewerList = ids;
  viewerIndex = index;
  showViewerPhoto();
  viewerDialog.showModal();
}

async function showViewerPhoto() {
  const img = $('#viewer-img');
  img.removeAttribute('src');
  const url = await photoUrl(viewerList[viewerIndex]);
  if (url) img.src = url;
  $('#viewer-count').textContent = viewerList.length > 1 ? `${viewerIndex + 1} / ${viewerList.length}` : '';
  $('#viewer-prev').hidden = viewerList.length < 2;
  $('#viewer-next').hidden = viewerList.length < 2;
}

function stepViewer(delta) {
  if (viewerList.length < 2) return;
  viewerIndex = (viewerIndex + delta + viewerList.length) % viewerList.length;
  showViewerPhoto();
}

/* ---------- Vue : argent en attente ---------- */

const amountDialog = $('#amount-dialog');
const amountForm = $('#amount-form');
let amountCtx = null;

function logRow(e) {
  const text = e.type === 'set' ? `Total corrigé à ${fmtMoney(e.value, e.cur)}` : fmtSigned(e.delta, e.cur);
  const cls = e.type === 'set' ? '' : e.delta < 0 ? 'pos' : '';
  const label = e.type === 'sub' ? 'Reçu ' : e.type === 'add' ? 'Dû ' : '';
  return `<li><span class="log-amount ${cls}">${label}${text}</span><time>${fmtDateTime(e.at)}</time>`
    + `${e.note ? `<span class="log-note">${esc(e.note)}</span>` : ''}</li>`;
}

function renderPending() {
  const log = data.pending.log.slice(-40).reverse();
  const card = cur => `<section class="owed-card">
      <p class="owed-cur">${cur === 'DZD' ? 'En dinars' : 'En euros'}</p>
      <p class="owed-big">${fmtMoney(data.pending[cur], cur)}</p>
      <div class="owed-actions">
        <button class="btn" data-amount="add" data-cur="${cur}">Ajouter</button>
        <button class="btn" data-amount="sub" data-cur="${cur}">Reçu</button>
        <button class="btn ghost" data-amount="set" data-cur="${cur}">Corriger</button>
      </div>
    </section>`;
  $('#view-pending').innerHTML = `
    <div class="owed-cards">${card('DZD')}${card('EUR')}</div>
    <section class="panel">
      <h2>Historique</h2>
      ${log.length
        ? `<ul class="log">${log.map(logRow).join('')}</ul>`
        : '<p class="empty-line">Chaque somme ajoutée ou reçue apparaîtra ici.</p>'}
    </section>`;
}

function openAmount(type, cur) {
  amountCtx = { type, cur };
  const sym = curSymbol(cur);
  const titles = { add: 'Ajouter une somme due', sub: 'Enregistrer un paiement reçu', set: 'Corriger le total' };
  const actions = { add: 'Ajouter', sub: 'Enregistrer', set: 'Corriger' };
  $('#amount-title').textContent = titles[type];
  $('#amount-label').textContent = type === 'set' ? `Nouveau total (${sym})` : `Montant (${sym})`;
  $('#amount-submit').textContent = actions[type];
  amountForm.reset();
  setFormError(amountForm, '');
  if (type === 'set') amountForm.elements.amount.value = numToInput(data.pending[cur]);
  amountDialog.showModal();
}

function submitAmount(e) {
  e.preventDefault();
  if (!amountCtx) return;
  const { type, cur } = amountCtx;
  const f = amountForm.elements;
  const v = parseAmount(f.amount.value);
  if (v == null || Number.isNaN(v) || (type !== 'set' && v === 0)) {
    setFormError(amountForm, 'Indique un montant valide, avec des chiffres et une virgule.');
    f.amount.focus();
    return;
  }
  const before = data.pending[cur];
  const after = round2(type === 'set' ? v : type === 'add' ? before + v : before - v);
  data.pending[cur] = after;
  data.pending.log.push({
    id: uid(),
    type,
    cur,
    delta: round2(after - before),
    value: after,
    note: f.note.value.trim(),
    at: new Date().toISOString(),
  });
  if (data.pending.log.length > 300) data.pending.log = data.pending.log.slice(-300);
  if (!save()) return;
  amountDialog.close();
  render();
  toast(type === 'add' ? 'Somme ajoutée.' : type === 'sub' ? 'Paiement enregistré.' : 'Total corrigé.');
}

/* ---------- Vue : réglages ---------- */

function renderSettings() {
  const cur = data.settings.currency;
  const auto = autoStateUrl();
  $('#view-settings').innerHTML = `
    <section class="panel">
      <h2>Devise des produits</h2>
      <p class="hint">Utilisée pour les prix d’achat, de vente et le bénéfice. Aucune conversion n’est faite.</p>
      <div class="seg-inline">
        <button class="${cur === 'EUR' ? 'on' : ''}" data-currency="EUR" aria-pressed="${cur === 'EUR'}">Euros (€)</button>
        <button class="${cur === 'DZD' ? 'on' : ''}" data-currency="DZD" aria-pressed="${cur === 'DZD'}">Dinars (DA)</button>
      </div>
    </section>

    <section class="panel">
      <h2>Données de veille</h2>
      <p class="hint">${auto
        ? 'L’adresse de state.json est trouvée automatiquement. Remplis ce champ seulement pour en utiliser une autre.'
        : 'Colle l’adresse « raw » de state.json dans ton dépôt GitHub.'}</p>
      <input type="url" class="text-input" id="state-url" value="${esc(data.settings.stateUrl)}"
        placeholder="${esc(auto || 'https://raw.githubusercontent.com/pseudo/depot/main/state.json')}" autocomplete="off" aria-label="Adresse de state.json">
      <div class="row"><button class="btn" id="btn-save-url">Enregistrer et tester</button></div>
    </section>

    ${githubSettingsHTML()}

    <section class="panel">
      <h2>Sauvegarde</h2>
      <p class="hint">Tes données sont uniquement sur ce téléphone, dans ce navigateur : ${lastExportText()}.
        La sauvegarde inclut les photos.</p>
      <div class="row">
        <button class="btn primary" id="btn-export">Exporter mes données</button>
        <label class="btn">Importer une sauvegarde<input type="file" id="import-file" accept="application/json,.json" hidden></label>
      </div>
      <p class="hint" id="persist-status" style="margin: 12px 0 0"></p>
    </section>

    <section class="panel danger">
      <h2>Tout effacer</h2>
      <p class="hint">Supprime les produits, l’argent en attente et les réglages de ce téléphone.</p>
      <button class="btn danger" id="btn-wipe">Effacer toutes les données</button>
    </section>`;
  updatePersistStatus();
}

function githubSettingsHTML() {
  const info = repoInfo();
  if (!info) {
    return `<section class="panel"><h2>Connexion GitHub</h2>
      <p class="hint">Dépôt non reconnu : la connexion GitHub demande une adresse de state.json de la forme raw.githubusercontent.com/pseudo/depot/branche/state.json.</p></section>`;
  }
  const repo = `<strong>${esc(info.owner)}/${esc(info.repo)}</strong>, branche ${esc(info.branch)}`;
  if (getToken()) {
    return `<section class="panel"><h2>Connexion GitHub</h2>
      <p class="hint">Connecté au dépôt ${repo}. Le token est enregistré uniquement sur ce téléphone et n’est pas inclus dans les sauvegardes.</p>
      <div class="row"><button class="btn" id="btn-gh-test">Tester la connexion</button>
        <button class="btn ghost" id="btn-gh-logout">Déconnecter</button></div></section>`;
  }
  return `<section class="panel"><h2>Connexion GitHub</h2>
    <p class="hint">Permet d’ajouter ou retirer des liens depuis l’app et de lancer une vérification immédiate sur le dépôt ${repo}.
      Crée un token « fine-grained » limité à ce seul dépôt, avec les permissions Contents et Actions en lecture et écriture.</p>
    <a class="link" href="https://github.com/settings/personal-access-tokens/new" target="_blank" rel="noopener">Créer un token sur GitHub</a>
    <input type="password" class="text-input gh-token" id="gh-token" placeholder="github_pat_…" autocomplete="off" aria-label="Token GitHub">
    <div class="row"><button class="btn primary" id="btn-gh-save">Connecter</button></div></section>`;
}

async function connectGitHub(token) {
  if (!token) { toast('Colle d’abord ton token GitHub.'); return; }
  setToken(token);
  try {
    const { config } = await fetchWatches();
    links = { status: 'ready', config, error: null };
    toast(`Connecté : ${plural(config.searches.length, 'lien surveillé', 'liens surveillés')}.`);
  } catch (e) {
    setToken('');
    toast(e.message || 'La connexion a échoué.');
  }
  render();
}

async function testGitHub() {
  try {
    const { config } = await fetchWatches();
    links = { status: 'ready', config, error: null };
    toast(`Connexion OK : ${plural(config.searches.length, 'lien surveillé', 'liens surveillés')}.`);
  } catch (e) {
    toast(e.message || 'La connexion a échoué.');
  }
}

async function updatePersistStatus() {
  const el = $('#persist-status');
  if (!el || !navigator.storage || !navigator.storage.persisted) return;
  try {
    const persisted = await navigator.storage.persisted();
    const estimate = navigator.storage.estimate ? await navigator.storage.estimate() : null;
    const used = estimate && estimate.usage ? ` Espace utilisé, photos comprises : ${(estimate.usage / 1e6).toLocaleString('fr-FR', { maximumFractionDigits: 1 })} Mo.` : '';
    el.innerHTML = (persisted
      ? 'Le navigateur protège ces données contre le nettoyage automatique.'
      : 'Le navigateur peut effacer ces données si le téléphone manque de place. <button class="link" id="btn-persist">Protéger mes données</button>') + used;
  } catch (e) { /* non disponible */ }
}

function downloadFile(file) {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(file);
  a.download = file.name;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
}

async function exportData() {
  const photos = {};
  for (const id of data.products.flatMap(p => p.photos || [])) {
    const blob = await getPhoto(id).catch(() => null);
    if (blob) photos[id] = await blobToDataUrl(blob);
  }
  const json = JSON.stringify({ app: 'stock-veille', exportedAt: new Date().toISOString(), data, photos });
  const file = new File([json], `stock-sauvegarde-${todayISO()}.json`, { type: 'application/json' });
  try {
    if (navigator.canShare && navigator.canShare({ files: [file] })) {
      await navigator.share({ files: [file], title: 'Sauvegarde Stock & Veille' });
    } else {
      downloadFile(file);
    }
  } catch (e) {
    if (e && e.name === 'AbortError') return;
    downloadFile(file);
  }
  data.lastExport = new Date().toISOString();
  save();
  render();
  toast('Sauvegarde exportée.');
}

async function importData(file) {
  try {
    const parsed = JSON.parse(await file.text());
    const incoming = parsed && parsed.data ? parsed.data : parsed;
    if (!incoming || !Array.isArray(incoming.products)) throw new Error('format');
    const msg = `Remplacer les données de ce téléphone par cette sauvegarde (${plural(incoming.products.length, 'produit')}) ?`;
    if (!confirm(msg)) return;
    const photos = parsed && parsed.photos && typeof parsed.photos === 'object' ? parsed.photos : {};
    await clearPhotos();
    forgetPhotoUrls([...photoUrls.keys()]);
    for (const [id, dataUrl] of Object.entries(photos)) {
      if (typeof dataUrl !== 'string' || !dataUrl.startsWith('data:image/')) continue;
      await putPhoto(id, await (await fetch(dataUrl)).blob());
    }
    data = normalize(incoming);
    save();
    render();
    toast(`Sauvegarde importée${Object.keys(photos).length ? `, avec ${plural(Object.keys(photos).length, 'photo')}` : ''}.`);
  } catch (e) {
    toast('Ce fichier n’est pas une sauvegarde de l’application.');
  }
}

function wipeData() {
  if (!confirm('Effacer toutes les données de ce téléphone ?')) return;
  if (!confirm('Dernière confirmation : sans sauvegarde exportée, rien ne pourra être récupéré.')) return;
  data = defaultData();
  save();
  clearPhotos();
  forgetPhotoUrls([...photoUrls.keys()]);
  try { localStorage.removeItem(WATCH_CACHE_KEY); } catch (e) { /* rien */ }
  setToken('');
  links = { status: 'idle', config: null, error: null };
  watchState = null;
  render();
  toast('Données effacées.');
}

/* ---------- Message temporaire ---------- */

let toastTimer = null;
function toast(msg) {
  const t = $('#toast');
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), 2600);
}

/* ---------- Évènements ---------- */

function bindEvents() {
  document.addEventListener('click', e => {
    const t = e.target;
    const go = t.closest('[data-go]');
    if (go) {
      if (go.dataset.filter) stockFilter = go.dataset.filter;
      show(go.dataset.go);
      return;
    }
    const tab = t.closest('.tabbar [data-view]');
    if (tab) { show(tab.dataset.view); return; }
    const removePhoto = t.closest('[data-remove-photo]');
    if (removePhoto) { removeFormPhoto(removePhoto.dataset.removePhoto); return; }
    const stripPhoto = t.closest('[data-viewer-index]');
    if (stripPhoto) { openViewer(formPhotos, Number(stripPhoto.dataset.viewerIndex)); return; }
    const cardPhoto = t.closest('[data-viewer-product]');
    if (cardPhoto) {
      const product = data.products.find(x => x.id === cardPhoto.dataset.viewerProduct);
      openViewer(product ? product.photos : []);
      return;
    }
    if (t.closest('#viewer-prev')) { stepViewer(-1); return; }
    if (t.closest('#viewer-next')) { stepViewer(1); return; }
    const edit = t.closest('[data-edit]');
    if (edit) { openProduct(edit.dataset.edit); return; }
    const chip = t.closest('[data-filter-chip]');
    if (chip) { stockFilter = chip.dataset.filterChip; renderStock(); return; }
    const amount = t.closest('[data-amount]');
    if (amount) { openAmount(amount.dataset.amount, amount.dataset.cur); return; }
    const currency = t.closest('[data-currency]');
    if (currency) {
      data.settings.currency = currency.dataset.currency;
      save();
      render();
      return;
    }
    const history = t.closest('[data-history]');
    if (history) { openHistory(history.dataset.history); return; }
    const refresh = t.closest('[data-refresh-link]');
    if (refresh) {
      if (refresh.closest('dialog')) refresh.closest('dialog').close();
      refreshLink(refresh.dataset.refreshLink);
      return;
    }
    const linkItem = t.closest('[data-link]');
    if (linkItem) { openLink(linkItem.dataset.link); return; }
    if (t.closest('#btn-link-add')) { openLink(null); return; }
    if (t.closest('#btn-link-delete')) { deleteLink(); return; }
    if (t.closest('#btn-links-retry')) { loadLinks(); return; }
    if (t.closest('#btn-check-now')) { checkNow(); return; }
    if (t.closest('#btn-gh-save')) { connectGitHub($('#gh-token').value.trim()); return; }
    if (t.closest('#btn-gh-test')) { testGitHub(); return; }
    if (t.closest('#btn-gh-logout')) {
      if (!confirm('Déconnecter GitHub de ce téléphone ?')) return;
      setToken('');
      links = { status: 'idle', config: null, error: null };
      render();
      toast('GitHub déconnecté.');
      return;
    }
    if (t.closest('[data-close]')) { t.closest('dialog').close(); return; }
    if (t.closest('#btn-settings')) { show('settings'); return; }
    if (t.closest('#fab')) { openProduct(null); return; }
    if (t.closest('#btn-delete')) { deleteProduct(); return; }
    if (t.closest('#btn-refresh')) { loadWatch(); return; }
    if (t.closest('#btn-export')) { exportData(); return; }
    if (t.closest('#btn-wipe')) { wipeData(); return; }
    if (t.closest('#btn-save-url')) {
      data.settings.stateUrl = $('#state-url').value.trim();
      save();
      watchState = null;
      links = { status: 'idle', config: null, error: null };
      toast('Adresse enregistrée, test en cours…');
      loadWatch().then(() => toast(watchError ? 'La lecture a échoué : vérifie l’adresse.' : 'Données de veille chargées.'));
      return;
    }
    if (t.closest('#btn-persist')) {
      navigator.storage.persist().then(ok => {
        toast(ok ? 'Données protégées.' : 'Refusé par le navigateur : installe d’abord l’application sur l’écran d’accueil.');
        updatePersistStatus();
      });
    }
  });

  document.addEventListener('input', e => {
    if (e.target.id === 'stock-search') {
      stockQuery = e.target.value;
      renderStockList();
    }
  });

  document.addEventListener('change', e => {
    if (e.target.id === 'notify-removed') {
      setNotifyRemoved(e.target.checked);
      return;
    }
    if (e.target.id === 'photo-input') {
      addPhotos(e.target.files);
      e.target.value = '';
      return;
    }
    if (e.target.id === 'import-file' && e.target.files && e.target.files[0]) {
      importData(e.target.files[0]);
      e.target.value = '';
    }
  });

  productForm.addEventListener('input', updateProductForm);
  productForm.addEventListener('change', e => {
    if (e.target.name === 'status' && e.target.value === 'sold' && !productForm.elements.soldDate.value) {
      productForm.elements.soldDate.value = todayISO();
    }
    updateProductForm();
  });
  productForm.addEventListener('submit', submitProduct);
  productDialog.addEventListener('close', () => {
    // Fermé sans enregistrer : on supprime les photos ajoutées entre-temps.
    if (!productSaved && addedInForm.size) {
      deletePhotos([...addedInForm]);
      forgetPhotoUrls([...addedInForm]);
    }
    addedInForm.clear();
  });
  let touchX = null;
  viewerDialog.addEventListener('touchstart', e => { touchX = e.touches[0].clientX; }, { passive: true });
  viewerDialog.addEventListener('touchend', e => {
    if (touchX == null) return;
    const dx = e.changedTouches[0].clientX - touchX;
    touchX = null;
    if (Math.abs(dx) > 50) stepViewer(dx < 0 ? 1 : -1);
  });
  linkForm.addEventListener('input', e => {
    if (e.target.name === 'name') linkNameAuto = false;
    if (e.target.name === 'url' && linkNameAuto) linkForm.elements.name.value = suggestName(e.target.value.trim());
  });
  linkForm.addEventListener('submit', submitLink);
  amountForm.addEventListener('submit', submitAmount);

  window.addEventListener('hashchange', () => {
    const view = location.hash.slice(1);
    if (TITLES[view] && view !== currentView) show(view);
  });

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') return;
    if (stateUrl() && watchIsStale()) loadWatch();
    else refreshWatchViews();
  });
}

/* ---------- Démarrage ---------- */

function init() {
  bindEvents();
  show(location.hash.slice(1) || 'home');
  if (stateUrl() && watchIsStale()) loadWatch();
  if (navigator.storage && navigator.storage.persisted) {
    navigator.storage.persisted().then(p => (p ? null : navigator.storage.persist())).catch(() => {});
  }
  if ('serviceWorker' in navigator && location.protocol === 'https:') {
    navigator.serviceWorker.register('sw.js').catch(() => {});
  }
}

init();

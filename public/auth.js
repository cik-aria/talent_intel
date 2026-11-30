/**
 * auth.js — PocketBase auth helpers for Talent Intelligence
 * Loaded by directory.html, profile.html and the other workspace pages
 */

// Opened from localhost the pages use a local PocketBase copy (UI development); deployed, production.
const PB_URL = ['localhost', '127.0.0.1'].includes(location.hostname) ? 'http://127.0.0.1:8095' : 'https://pb.example.com';

// Token helpers
function pbGetToken()   { return localStorage.getItem('pb_token'); }
function pbIsLoggedIn() { return !!pbGetToken(); }
function pbGetUser()    {
  try { return JSON.parse(localStorage.getItem('pb_user') || 'null'); } catch { return null; }
}
let pbAuthVersion = 0;
let pbCacheCleanup = null;
function pbSessionStamp() { return JSON.stringify([PB_URL, pbGetUser()?.id || '', pbGetToken(), pbAuthVersion]); }
function pbSessionIsCurrent(stamp) { return !!pbGetToken() && stamp === pbSessionStamp(); }
function pbInvalidateSession() {
  pbAuthVersion++;
  if (document.body) document.body.style.visibility = 'hidden';
  globalThis.dispatchEvent?.(new Event('talent-auth-change'));
}
function pbClearPrivateCache() {
  if (pbCacheCleanup) return pbCacheCleanup;
  if (!globalThis.indexedDB) return Promise.resolve();
  // Clear first: another tab may keep a database handle open and block deletion.
  pbCacheCleanup = new Promise((resolve, reject) => {
    const request = indexedDB.open('talent_directory', 1);
    request.onerror = () => reject(request.error);
    request.onsuccess = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains('snapshot')) { db.close(); resolve(); return; }
      const tx = db.transaction('snapshot', 'readwrite');
      tx.objectStore('snapshot').clear();
      tx.oncomplete = () => { db.close(); resolve(); };
      tx.onerror = tx.onabort = () => { db.close(); reject(tx.error); };
    };
  }).then(() => new Promise(resolve => {
    const request = indexedDB.deleteDatabase('talent_directory');
    request.onsuccess = request.onerror = request.onblocked = () => resolve();
  })).catch(() => {}).finally(() => { pbCacheCleanup = null; });
  return pbCacheCleanup;
}
function pbSaveAuth(token, user) {
  localStorage.setItem('pb_token', token);
  localStorage.setItem('pb_user', JSON.stringify(user));
}
function pbClearAuth() {
  localStorage.removeItem('pb_token');
  localStorage.removeItem('pb_user');
  pbInvalidateSession();
  return pbClearPrivateCache();
}

globalThis.addEventListener?.('storage', async event => {
  if (event.key !== null && !['pb_token', 'pb_user'].includes(event.key)) return;
  pbInvalidateSession();
  await pbClearPrivateCache();
  location.replace('login.html');
});

// API calls
async function pbLogin(email, password) {
  const r = await fetch(`${PB_URL}/api/collections/users/auth-with-password`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ identity: email, password })
  });
  const data = await r.json();
  if (!r.ok) throw new Error(data.message || 'Login failed');
  pbSaveAuth(data.token, data.record);
  return data.record;
}

async function pbLogout() {
  await pbClearAuth();
  location.replace('login.html');
}

async function pbFindBySlug(slug) {
  const r = await fetch(
    `${PB_URL}/api/collections/people/records?filter=${encodeURIComponent('slug="'+slug+'"')}&perPage=1`,
    { headers: { 'Authorization': `Bearer ${pbGetToken()}` } }
  );
  if (!r.ok) return null;
  const data = await r.json();
  return data.items?.[0] || null;
}

// The succession and pathways reports link people by record id, the others by slug.
async function pbFindById(id) {
  if (!/^[a-z0-9]{15}$/.test(id)) return null;
  const r = await fetch(`${PB_URL}/api/collections/people/records/${id}`, { headers: { 'Authorization': `Bearer ${pbGetToken()}` } });
  return r.ok ? r.json() : null;
}

// Fetch a large precomputed blob (relationships graph, succession, pathways)
// from the site_datasets collection. Returns the parsed payload, or null on
// auth failure (caller should redirect to login).
async function pbFetchDataset(key) {
  const r = await fetch(
    `${PB_URL}/api/collections/site_datasets/records?filter=${encodeURIComponent('key="'+key+'"')}&perPage=1`,
    { headers: { 'Authorization': `Bearer ${pbGetToken()}` } }
  );
  if (r.status === 401 || r.status === 403) { await pbClearAuth(); return null; }
  if (!r.ok) throw new Error('Dataset fetch failed: HTTP ' + r.status);
  const data = await r.json();
  const rec  = data.items?.[0];
  return rec ? rec.payload : null;
}

async function pbPatchRecord(id, payload) {
  const r = await fetch(`${PB_URL}/api/collections/people/records/${id}`, {
    method: 'PATCH',
    headers: {
      'Content-Type': 'application/json',
      'Authorization': `Bearer ${pbGetToken()}`
    },
    body: JSON.stringify(payload)
  });
  const data = await r.json();
  if (!r.ok) throw new Error(data.message || 'Update failed');
  return data;
}

// Formatting
// ISO date/datetime string -> dd/mm/yyyy. Used everywhere a date is shown in
// the header so the format is consistent across pages (not the raw yyyy-mm-dd
// PocketBase returns).
function fmtDMY(isoStr) {
  if (!isoStr) return '';
  const d = new Date(isoStr);
  if (isNaN(d)) return '';
  const dd = String(d.getUTCDate()).padStart(2, '0');
  const mm = String(d.getUTCMonth() + 1).padStart(2, '0');
  return `${dd}/${mm}/${d.getUTCFullYear()}`;
}

// Populate #last-updated with PocketBase's latest canonical write timestamp,
// including DOB-only updates, via a single cheap sorted query
// (perPage=1) rather than requiring the page to have loaded the full
// dataset itself — lets every header show the same freshness date.
async function pbRenderLastUpdated() {
  const el = document.getElementById('last-updated');
  if (!el || !pbIsLoggedIn()) return;
  try {
    const r = await fetch(
      `${PB_URL}/api/collections/people/records?sort=-updated&perPage=1&fields=updated`,
      { headers: { 'Authorization': `Bearer ${pbGetToken()}` } }
    );
    if (!r.ok) return;
    const data = await r.json();
    const updated = data.items?.[0]?.updated;
    if (updated) el.textContent = 'Updated ' + fmtDMY(updated);
  } catch { /* non-critical, leave blank */ }
}

// Auth UI
function updateAuthUI() {
  const user     = pbGetUser();
  const loggedIn = pbIsLoggedIn();
  const authBtn  = document.getElementById('auth-btn');

  if (authBtn) {
    if (loggedIn) {
      const label = user?.email?.split('@')[0] || 'Logout';
      authBtn.innerHTML = `
        <svg width="12" height="12" fill="none" viewBox="0 0 20 20" style="flex-shrink:0">
          <circle cx="10" cy="7" r="4" stroke="currentColor" stroke-width="1.6"/>
          <path d="M3 17c0-3.314 3.134-6 7-6s7 2.686 7 6" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>
        </svg>
        ${label}`;
      authBtn.title   = 'Click to logout';
      authBtn.onclick = () => { pbLogout(); };
    } else {
      authBtn.innerHTML = `
        <svg width="12" height="12" fill="none" viewBox="0 0 20 20" style="flex-shrink:0">
          <circle cx="10" cy="7" r="4" stroke="currentColor" stroke-width="1.6"/>
          <path d="M3 17c0-3.314 3.134-6 7-6s7 2.686 7 6" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>
        </svg>
        Login`;
      authBtn.title   = 'Sign in';
      authBtn.onclick = () => { location.href = 'login.html?next=' + encodeURIComponent(location.pathname + location.search); };
    }
  }

}

// Login modal
function showLoginModal() {
  document.getElementById('login-modal').style.display = 'flex';
  setTimeout(() => document.getElementById('login-email').focus(), 50);
}

function hideLoginModal() {
  document.getElementById('login-modal').style.display = 'none';
  document.getElementById('login-error').textContent = '';
  document.getElementById('login-password').value = '';
}

async function handleLogin() {
  const email    = document.getElementById('login-email').value.trim();
  const password = document.getElementById('login-password').value;
  const errEl    = document.getElementById('login-error');
  const btn      = document.getElementById('login-submit-btn');

  errEl.textContent = '';
  btn.disabled      = true;
  btn.textContent   = 'Signing in…';

  try {
    await pbLogin(email, password);
    hideLoginModal();
    updateAuthUI();
  } catch (e) {
    errEl.textContent = e.message;
  } finally {
    btn.disabled    = false;
    btn.textContent = 'Sign in';
  }
}

function injectLoginModal() {
  const el = document.createElement('div');
  el.id = 'login-modal';
  el.style.cssText = 'display:none;position:fixed;inset:0;background:rgba(0,0,0,0.45);z-index:3000;align-items:center;justify-content:center;';
  el.innerHTML = `
    <div style="background:white;border-radius:14px;padding:32px;width:360px;max-width:90vw;box-shadow:0 12px 48px rgba(0,0,0,0.2);">
      <div style="font-size:18px;font-weight:800;color:#0d0d0d;margin-bottom:6px;">Sign in</div>
      <div style="font-size:12px;color:#7f7f7f;margin-bottom:24px;">Talent Intelligence — authorised access only</div>
      <div style="margin-bottom:14px;">
        <label style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.06em;color:#7f7f7f;display:block;margin-bottom:6px;">Email</label>
        <input id="login-email" type="email" placeholder="your@email.com"
          style="width:100%;border:1px solid #e2e5ec;border-radius:8px;padding:10px 12px;font-size:14px;outline:none;transition:border-color 0.15s;"
          onfocus="this.style.borderColor='#2b3889'" onblur="this.style.borderColor='#e2e5ec'"
          onkeydown="if(event.key==='Enter')handleLogin()">
      </div>
      <div style="margin-bottom:6px;">
        <label style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.06em;color:#7f7f7f;display:block;margin-bottom:6px;">Password</label>
        <input id="login-password" type="password" placeholder="••••••••"
          style="width:100%;border:1px solid #e2e5ec;border-radius:8px;padding:10px 12px;font-size:14px;outline:none;transition:border-color 0.15s;"
          onfocus="this.style.borderColor='#2b3889'" onblur="this.style.borderColor='#e2e5ec'"
          onkeydown="if(event.key==='Enter')handleLogin()">
      </div>
      <div id="login-error" style="font-size:12px;color:#dc2626;min-height:20px;margin-bottom:14px;padding-top:4px;"></div>
      <div style="display:flex;gap:10px;">
        <button id="login-submit-btn" onclick="handleLogin()"
          style="flex:1;background:#2b3889;color:white;border:none;border-radius:8px;padding:11px;font-size:14px;font-weight:700;cursor:pointer;transition:background 0.15s;"
          onmouseover="this.style.background='#1e2a6b'" onmouseout="this.style.background='#2b3889'">
          Sign in
        </button>
        <button onclick="hideLoginModal()"
          style="border:1px solid #e2e5ec;border-radius:8px;padding:11px 18px;font-size:14px;background:white;cursor:pointer;color:#404040;">
          Cancel
        </button>
      </div>
    </div>`;
  el.addEventListener('click', e => { if (e.target === el) hideLoginModal(); });
  document.body.appendChild(el);
}

// Brand logo
// Shared across every header page. Injected (not duplicated per-file) so the
// ~6KB of path data only lives in one place. Wordmark recolored to white
// (original is dark grey, meant for a light background) so it reads against
// the topbar's navy gradient; the green mark is kept as-is.

const BRAND_LOGO_SVG = `<svg viewBox="0 0 189 58" style="height:38px;width:auto;flex-shrink:0;display:block;" xmlns="http://www.w3.org/2000/svg">
<style>.kh-mark{fill:#ffffff;}.kh-text{fill:#ffffff;}</style>
<path class="kh-mark" d="M53.5,50c0-12.3-7.8-21.1-7.8-21.1c8.5-10,7.6-21.1,7.6-21.1H43c0,0,0.8-3.5,0.4-7.9c-0.6,0-16.7,0-16.7,0
	S10.7,0,10.1,0c-0.4,4.5,0.4,7.9,0.4,7.9H0.2c0,0-0.9,11,7.6,21.1C7.8,29,0,37.8,0,50h10.6c0,0-0.6,3.3-0.6,8h33.6
	c0-4.7-0.6-8-0.6-8H53.5L53.5,50z M49.5,11.5c-0.7,8.9-6,15-6,15c-3.4-3.1-5.6-4.5-5.6-4.5c4.2-6.9,4.4-10.5,4.4-10.5L49.5,11.5
	L49.5,11.5z M22.5,29c0,0-2.7,2.1-5,4.3c0,0-3-1.8-5.6-4.3c0,0,2.1-2.2,5.6-4.3C17.6,24.7,19.4,26.3,22.5,29z M26.8,17.2
	c0,0,2,2.7,5.9,5.4c0,0-2.1,2.8-5.9,4.3l0,0l0,0c-3.8-1.4-5.9-4.3-5.9-4.3C24.8,19.9,26.7,17.2,26.8,17.2 M26.8,31.1
	c3.8,1.4,5.9,4.3,5.9,4.3c-3.3,2.3-5.2,4.6-5.7,5.2c-0.1,0.1-0.2,0.2-0.2,0.2h-0.1c0,0-0.1-0.1-0.2-0.2c-0.5-0.7-2.4-3-5.7-5.2
	C20.8,35.3,22.9,32.5,26.8,31.1 M31,29c3.1-2.7,4.9-4.3,4.9-4.3c3.5,2.1,5.6,4.3,5.6,4.3c-2.6,2.5-5.6,4.3-5.6,4.3
	C33.7,31.1,31,29,31,29z M13.6,3.6H40c0,0,0.4,9.8-5.1,16.7c0,0-2.7-1.7-4.7-4.5c-0.8-1.2-1.3-2.4-1.5-3.9c-0.3-2-0.2-4.3-0.2-4.3
	H25c0,0,0.1,2.3-0.2,4.3c-0.2,1.5-0.7,2.7-1.5,3.9c-2,2.8-4.7,4.5-4.7,4.5C13.2,13.5,13.6,3.6,13.6,3.6L13.6,3.6z M4,11.5h7.2
	c0,0,0.3,3.6,4.4,10.5c0,0-2.2,1.4-5.6,4.5C10,26.5,4.7,20.5,4,11.5L4,11.5z M4,46.3c0.7-8.9,6-15,6-15c3.4,3.1,5.6,4.5,5.6,4.5
	c-4.2,6.9-4.4,10.5-4.4,10.5H4z M40,54.4H13.6c0,0-0.4-9.8,5.1-16.7c0,0,2.7,1.7,4.7,4.5c0.8,1.2,1.3,2.4,1.5,3.9
	c0.3,2,0.2,4.3,0.2,4.3h3.5c0,0-0.1-2.3,0.2-4.3c0.2-1.5,0.7-2.7,1.5-3.9c2-2.8,4.7-4.5,4.7-4.5C40.3,44.5,40,54.4,40,54.4L40,54.4
	z M37.9,35.9c0,0,2.2-1.4,5.6-4.5c0,0,5.3,6.1,6,15h-7.2C42.3,46.3,42,42.7,37.9,35.9L37.9,35.9z"/>
<path class="kh-text" d="M69.1,15.1c0-2.1,0-2.5-1.2-2.6l-0.5,0c-0.1-0.1-0.1-0.5,0-0.5c1,0,1.7,0.1,2.6,0.1c0.8,0,1.5,0,2.4-0.1
	c0.1,0.1,0.2,0.4,0,0.5l-0.4,0c-1.2,0.1-1.2,0.4-1.2,2.6v2.4c0,0.4,0,0.8,0.3,0.8c0.2,0,0.4-0.1,0.6-0.2c0.3-0.2,0.8-0.8,1.1-1
	l2.2-2.2c0.4-0.4,1.4-1.4,1.6-1.7c0.1-0.1,0.1-0.2,0.1-0.3c0-0.1-0.1-0.1-0.4-0.2l-0.6-0.1c-0.1-0.1-0.1-0.4,0-0.5
	c0.7,0,1.5,0.1,2.3,0.1c0.7,0,1.4,0,2-0.1c0.1,0.1,0.2,0.4,0,0.5c-0.5,0-1.3,0.2-1.9,0.6c-0.6,0.3-1.7,1.3-2.9,2.4l-1.9,1.7
	c-0.3,0.3-0.5,0.5-0.5,0.6c0,0.1,0.1,0.3,0.4,0.6c2,2.2,3.5,4.1,5.1,5.7c0.5,0.5,0.9,0.8,1.6,0.8l0.6,0.1c0.1,0.1,0.1,0.5,0,0.5
	c-0.5,0-1.3-0.1-2.3-0.1c-0.8,0-1.6,0-2.5,0.1c-0.1,0-0.2-0.4-0.1-0.5l0.5-0.1c0.3,0,0.5-0.1,0.5-0.2c0-0.1-0.1-0.3-0.3-0.5
	c-0.4-0.5-0.9-1-1.7-1.9l-1.6-1.8c-1.2-1.3-1.5-1.7-2-1.7c-0.3,0-0.4,0.3-0.4,1v2.6c0,2.1,0,2.4,1.2,2.6l0.6,0.1
	c0.1,0.1,0.1,0.5,0,0.5c-1,0-1.7-0.1-2.5-0.1c-0.8,0-1.5,0-2.4,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.4-0.1c1.1-0.2,1.1-0.4,1.1-2.6
	L69.1,15.1L69.1,15.1z"/>
<path class="kh-text" d="M86.9,19c-1,0-1,0-1,0.7v2.9c0,2.1,0.1,2.4,1.3,2.6l0.6,0.1c0.1,0.1,0.1,0.5,0,0.5c-1.1,0-1.8-0.1-2.6-0.1
	c-0.9,0-1.6,0-2.4,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.4-0.1c1.2-0.2,1.2-0.4,1.2-2.6v-7.4c0-2.1-0.1-2.5-1.2-2.6l-0.5,0
	c-0.1-0.1-0.1-0.5,0-0.5c1,0,1.7,0.1,2.6,0.1c0.8,0,1.5,0,2.4-0.1c0.1,0.1,0.2,0.4,0,0.5l-0.4,0c-1.2,0.1-1.2,0.4-1.2,2.6v2.4
	c0,0.6,0,0.7,1,0.7h5.9c1,0,1,0,1-0.7v-2.4c0-2.1,0-2.5-1.3-2.6l-0.4,0c-0.1-0.1-0.1-0.5,0-0.5c0.9,0,1.6,0.1,2.5,0.1
	s1.5,0,2.4-0.1c0.1,0.1,0.2,0.4,0,0.5l-0.4,0c-1.2,0.1-1.2,0.4-1.2,2.6v7.4c0,2.1,0,2.4,1.2,2.6l0.5,0.1c0.1,0.1,0.1,0.5,0,0.5
	c-1,0-1.7-0.1-2.5-0.1c-0.8,0-1.6,0-2.5,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.4-0.1c1.3-0.2,1.3-0.4,1.3-2.6v-2.9c0-0.6,0-0.7-1-0.7H86.9
	L86.9,19z"/>
<path class="kh-text" d="M107.8,20.8c-0.1-0.5-0.2-0.5-0.8-0.5h-3.1c-0.5,0-0.6,0.1-0.8,0.5l-0.7,2.1c-0.3,0.9-0.5,1.5-0.5,1.7
	c0,0.2,0.1,0.4,0.6,0.4l0.7,0.1c0.1,0.1,0.1,0.4,0,0.5c-0.5,0-1.2,0-2.1-0.1c-0.7,0-1.4,0-2,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.7-0.1
	c0.5,0,0.9-0.3,1.2-1c0.4-0.9,0.9-2.3,1.8-4.6l2.1-5.5c0.3-0.7,0.4-1.1,0.4-1.5c0.5-0.1,0.8-0.5,1.1-0.8c0.1,0,0.3,0,0.3,0.2
	c0.3,0.9,0.6,1.8,0.9,2.7l2.8,8.2c0.6,1.8,0.9,2.1,1.8,2.2l0.6,0.1c0.1,0.1,0.1,0.4,0,0.5c-0.8,0-1.6-0.1-2.5-0.1
	c-1,0-1.8,0-2.4,0.1c-0.2-0.1-0.2-0.4,0-0.5l0.6-0.1c0.4,0,0.7-0.2,0.7-0.4c0-0.2-0.1-0.6-0.3-1.1L107.8,20.8L107.8,20.8z
	 M103.7,19c-0.2,0.5-0.1,0.5,0.4,0.5h2.5c0.6,0,0.6-0.1,0.5-0.6l-1.1-3.3c-0.2-0.5-0.4-1-0.5-1.3h0c-0.1,0.1-0.3,0.6-0.5,1.2
	L103.7,19z"/>
<path class="kh-text" d="M120.7,16.3c1.1-1.5,1.7-2.3,2-2.9c0.1-0.2,0.2-0.4,0.2-0.5c0-0.1-0.2-0.2-0.7-0.2h-3.1
	c-1.6,0-2.6,0.1-3.1,0.7c-0.4,0.5-0.7,1-0.9,1.4c-0.2,0.1-0.4,0-0.5-0.1c0.2-0.7,0.6-1.9,0.8-3.1c0.1-0.1,0.2-0.1,0.4,0
	c0.1,0.5,0.4,0.5,2,0.5h5.4c1.5,0,2.1,0,2.4-0.1c0.1,0,0.1,0.1,0.1,0.2c-0.6,0.5-2.3,2.8-3.4,4.4l-3.4,4.9c-0.2,0.3-2,2.9-2,3.2
	c0,0.2,0.2,0.2,0.6,0.3c0.5,0,1.6,0,3.1,0c1.3,0,3,0,3.8-0.5c0.6-0.3,1.1-1.1,1.4-1.9c0.2-0.1,0.5,0,0.5,0.1
	c-0.2,0.9-0.6,2.4-0.9,2.9c-1.1,0-2.3-0.1-3.8-0.1h-5.3c-1.1,0-1.8,0-2.3,0.1c-0.1,0-0.1-0.1-0.1-0.2c0.4-0.4,1.6-1.9,2.2-2.8
	L120.7,16.3z"/>
<path class="kh-text" d="M136.5,20.8c-0.1-0.5-0.2-0.5-0.9-0.5h-3.1c-0.5,0-0.6,0.1-0.8,0.5l-0.7,2.1c-0.3,0.9-0.5,1.5-0.5,1.7
	c0,0.2,0.1,0.4,0.6,0.4l0.7,0.1c0.1,0.1,0.1,0.4,0,0.5c-0.5,0-1.2,0-2.1-0.1c-0.7,0-1.4,0-2,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.7-0.1
	c0.5,0,0.9-0.3,1.2-1c0.4-0.9,0.9-2.3,1.8-4.6l2.1-5.5c0.3-0.7,0.4-1.1,0.4-1.5c0.5-0.1,0.8-0.5,1.1-0.8c0.1,0,0.3,0,0.3,0.2
	c0.3,0.9,0.6,1.8,0.9,2.7l2.8,8.2c0.6,1.8,0.9,2.1,1.7,2.2l0.6,0.1c0.1,0.1,0.1,0.4,0,0.5c-0.8,0-1.6-0.1-2.5-0.1
	c-1,0-1.8,0-2.4,0.1c-0.2-0.1-0.2-0.4,0-0.5l0.6-0.1c0.4,0,0.7-0.2,0.7-0.4c0-0.2-0.1-0.6-0.3-1.1L136.5,20.8z M132.4,19
	c-0.2,0.5-0.1,0.5,0.4,0.5h2.5c0.6,0,0.6-0.1,0.5-0.6l-1.1-3.3c-0.2-0.5-0.4-1-0.5-1.3h0c-0.1,0.1-0.3,0.6-0.5,1.2L132.4,19
	L132.4,19z"/>
<path class="kh-text" d="M155.9,22.1c0,0.6,0,3,0.1,3.6c0,0.1-0.2,0.2-0.4,0.2c-0.2-0.3-0.8-1.1-2.6-3.1l-4.8-5.4
	c-0.6-0.6-2-2.3-2.4-2.8h0c-0.1,0.2-0.1,0.7-0.1,1.3v4.5c0,1,0,3.6,0.4,4.2c0.1,0.2,0.5,0.4,1,0.4l0.6,0.1c0.1,0.2,0.1,0.4,0,0.5
	c-0.9,0-1.6-0.1-2.4-0.1c-0.9,0-1.4,0-2.1,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.6-0.1c0.5-0.1,0.8-0.2,0.9-0.4c0.3-0.7,0.3-3.2,0.3-4.2
	v-5.9c0-0.6,0-1-0.4-1.5c-0.3-0.3-0.8-0.4-1.3-0.5l-0.4,0c-0.1-0.1-0.1-0.4,0-0.5c0.9,0.1,2,0.1,2.3,0.1c0.3,0,0.7,0,0.9-0.1
	c0.4,1,2.8,3.7,3.5,4.5l2,2.2c1.4,1.6,2.4,2.7,3.4,3.7h0c0.1-0.1,0.1-0.4,0.1-0.9v-4.4c0-1,0-3.6-0.4-4.2c-0.1-0.2-0.5-0.3-1.3-0.4
	l-0.4,0c-0.1-0.1-0.1-0.5,0-0.5c0.9,0,1.6,0.1,2.4,0.1c0.9,0,1.4,0,2.1-0.1c0.2,0.1,0.2,0.4,0,0.5l-0.3,0c-0.7,0.1-1.1,0.3-1.2,0.4
	c-0.4,0.7-0.3,3.3-0.3,4.2L155.9,22.1L155.9,22.1z"/>
<path class="kh-text" d="M167.5,20.8c-0.1-0.5-0.2-0.5-0.8-0.5h-3.1c-0.5,0-0.6,0.1-0.8,0.5l-0.7,2.1c-0.3,0.9-0.5,1.5-0.5,1.7
	c0,0.2,0.1,0.4,0.6,0.4l0.7,0.1c0.1,0.1,0.1,0.4,0,0.5c-0.5,0-1.2,0-2.1-0.1c-0.7,0-1.4,0-2,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.7-0.1
	c0.5,0,0.9-0.3,1.2-1c0.4-0.9,0.9-2.3,1.8-4.6l2.1-5.5c0.3-0.7,0.4-1.1,0.4-1.5c0.5-0.1,0.8-0.5,1.1-0.8c0.1,0,0.3,0,0.3,0.2
	c0.3,0.9,0.6,1.8,0.9,2.7l2.8,8.2c0.6,1.8,0.9,2.1,1.7,2.2l0.6,0.1c0.1,0.1,0.1,0.4,0,0.5c-0.8,0-1.6-0.1-2.5-0.1
	c-1,0-1.8,0-2.4,0.1c-0.2-0.1-0.2-0.4,0-0.5l0.6-0.1c0.4,0,0.7-0.2,0.7-0.4c0-0.2-0.1-0.6-0.3-1.1L167.5,20.8L167.5,20.8z
	 M163.5,19c-0.2,0.5-0.1,0.5,0.4,0.5h2.5c0.6,0,0.6-0.1,0.5-0.6l-1.1-3.3c-0.2-0.5-0.4-1-0.5-1.3h0c-0.1,0.1-0.3,0.6-0.5,1.2
	L163.5,19z"/>
<path class="kh-text" d="M178.6,19c-1,0-1,0-1,0.7v2.9c0,2.1,0.1,2.4,1.3,2.6l0.6,0.1c0.1,0.1,0.1,0.5,0,0.5c-1.1,0-1.8-0.1-2.6-0.1
	c-0.9,0-1.6,0-2.4,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.3-0.1c1.2-0.2,1.2-0.4,1.2-2.6v-7.4c0-2.1-0.1-2.5-1.2-2.6l-0.5,0
	c-0.1-0.1-0.1-0.5,0-0.5c1,0,1.7,0.1,2.6,0.1c0.8,0,1.5,0,2.4-0.1c0.1,0.1,0.2,0.4,0,0.5l-0.4,0c-1.2,0.1-1.2,0.4-1.2,2.6v2.4
	c0,0.6,0,0.7,1,0.7h5.9c1,0,1,0,1-0.7v-2.4c0-2.1,0-2.5-1.3-2.6l-0.4,0c-0.1-0.1-0.1-0.5,0-0.5c0.9,0,1.6,0.1,2.5,0.1
	c0.8,0,1.5,0,2.4-0.1c0.1,0.1,0.2,0.4,0,0.5l-0.4,0c-1.2,0.1-1.2,0.4-1.2,2.6v7.4c0,2.1,0,2.4,1.2,2.6l0.5,0.1
	c0.1,0.1,0.1,0.5,0,0.5c-1,0-1.7-0.1-2.5-0.1c-0.8,0-1.6,0-2.5,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.4-0.1c1.3-0.2,1.3-0.4,1.3-2.6v-2.9
	c0-0.6,0-0.7-1-0.7H178.6z"/>
<path class="kh-text" d="M80.5,42.6c0,0.6,0,3,0.1,3.6c0,0.1-0.2,0.2-0.4,0.2c-0.2-0.3-0.8-1.1-2.6-3.1l-4.8-5.4
	c-0.6-0.6-2-2.3-2.4-2.8h0c-0.1,0.2-0.1,0.7-0.1,1.3v4.5c0,1,0,3.6,0.4,4.2c0.1,0.2,0.5,0.3,1.1,0.4l0.6,0.1c0.1,0.2,0.1,0.4,0,0.5
	c-0.9,0-1.6-0.1-2.4-0.1c-0.9,0-1.4,0-2.1,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.6-0.1c0.5-0.1,0.8-0.2,0.9-0.4c0.3-0.7,0.3-3.2,0.3-4.2V35
	c0-0.6,0-1-0.5-1.5c-0.3-0.3-0.8-0.4-1.3-0.5l-0.4,0c-0.1-0.1-0.1-0.4,0-0.5c0.9,0.1,2,0.1,2.3,0.1c0.3,0,0.7,0,0.9-0.1
	c0.4,1,2.8,3.7,3.5,4.5l2,2.2c1.4,1.6,2.4,2.7,3.4,3.7h0c0.1-0.1,0.1-0.4,0.1-0.9v-4.4c0-1,0-3.6-0.4-4.2c-0.1-0.2-0.5-0.3-1.3-0.4
	l-0.3,0c-0.1-0.1-0.1-0.5,0-0.5c0.9,0,1.6,0.1,2.4,0.1c0.9,0,1.4,0,2.1-0.1c0.2,0.1,0.2,0.4,0,0.5L82,33c-0.7,0.1-1.1,0.3-1.2,0.4
	c-0.3,0.7-0.3,3.3-0.3,4.2L80.5,42.6L80.5,42.6z"/>
<path class="kh-text" d="M92.1,41.3c-0.1-0.5-0.2-0.5-0.8-0.5h-3.1c-0.5,0-0.6,0.1-0.8,0.5l-0.7,2.1c-0.3,0.9-0.5,1.5-0.5,1.7
	c0,0.2,0.1,0.4,0.6,0.4l0.7,0.1c0.1,0.1,0.1,0.4,0,0.5c-0.5,0-1.2,0-2.1-0.1c-0.7,0-1.4,0-2,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.7-0.1
	c0.5,0,1-0.3,1.2-1c0.4-0.9,0.9-2.3,1.8-4.6l2.1-5.5c0.3-0.7,0.4-1.1,0.4-1.5c0.5-0.1,0.8-0.5,1.1-0.8c0.1,0,0.3,0,0.3,0.2
	c0.3,0.9,0.6,1.8,0.9,2.7l2.8,8.2c0.6,1.8,0.9,2.1,1.8,2.2l0.6,0.1c0.1,0.1,0.1,0.4,0,0.5c-0.8,0-1.6-0.1-2.5-0.1
	c-1,0-1.8,0-2.4,0.1c-0.2-0.1-0.2-0.4,0-0.5l0.6-0.1c0.4,0,0.7-0.2,0.7-0.4c0-0.2-0.1-0.6-0.3-1.1L92.1,41.3L92.1,41.3z M88.1,39.5
	c-0.2,0.5-0.1,0.5,0.4,0.5H91c0.6,0,0.6-0.1,0.5-0.6L90.4,36c-0.2-0.5-0.4-1-0.5-1.3h0c-0.1,0.1-0.3,0.6-0.5,1.2L88.1,39.5
	L88.1,39.5z"/>
<path class="kh-text" d="M102.4,46.4c-1.7,0-2.8-0.5-3.2-0.8c-0.2-0.5-0.5-1.9-0.6-2.9c0.1-0.1,0.4-0.2,0.5-0.1c0.3,1,1.2,3,3.5,3
	c1.7,0,2.6-1.1,2.6-2.4c0-0.9-0.2-1.9-1.7-2.9l-2-1.3c-1-0.7-2.2-1.8-2.2-3.5c0-1.9,1.5-3.5,4.2-3.5c0.6,0,1.4,0.1,1.9,0.3
	c0.3,0.1,0.6,0.1,0.7,0.1c0.2,0.5,0.4,1.6,0.4,2.5c-0.1,0.1-0.4,0.2-0.5,0.1c-0.3-1-0.8-2.3-2.8-2.3c-2,0-2.5,1.3-2.5,2.3
	c0,1.2,1,2,1.8,2.5l1.6,1c1.3,0.8,2.6,2,2.6,3.9C106.8,44.8,105.1,46.4,102.4,46.4L102.4,46.4z"/>
<path class="kh-text" d="M111.8,35.6c0-2.2,0-2.5-1.3-2.6l-0.5,0c-0.1-0.1-0.1-0.5,0-0.5c1,0,1.7,0.1,2.6,0.1c0.9,0,1.5,0,2.6-0.1
	c0.1,0.1,0.2,0.4,0,0.5l-0.5,0c-1.2,0.1-1.3,0.5-1.3,2.6v7.3c0,2.2,0,2.5,1.3,2.6l0.5,0.1c0.1,0.1,0.1,0.4,0,0.5
	c-1,0-1.7-0.1-2.6-0.1s-1.6,0-2.6,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.5-0.1c1.2-0.1,1.3-0.4,1.3-2.6V35.6z"/>
<path class="kh-text" d="M118.3,39.4c0-4.1,3.1-7.2,7.3-7.2c4.8,0,7.2,3.4,7.2,7c0,4.1-3.2,7.1-7.2,7.1C121,46.4,118.3,43.1,118.3,39.4
	z M130.7,39.9c0-3.4-1.5-7-5.4-7c-2.1,0-4.9,1.5-4.9,5.9c0,3,1.5,7,5.5,7C128.3,45.7,130.7,43.9,130.7,39.9L130.7,39.9z"/>
<path class="kh-text" d="M148.7,42.6c0,0.6,0,3,0.1,3.6c0,0.1-0.2,0.2-0.4,0.2c-0.2-0.3-0.8-1.1-2.6-3.1l-4.8-5.4
	c-0.6-0.6-2-2.3-2.4-2.8h0c-0.1,0.2-0.1,0.7-0.1,1.3v4.5c0,1,0,3.6,0.4,4.2c0.1,0.2,0.5,0.3,1,0.4l0.6,0.1c0.1,0.2,0.1,0.4,0,0.5
	c-0.9,0-1.6-0.1-2.4-0.1c-0.9,0-1.4,0-2.1,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.6-0.1c0.5-0.1,0.8-0.2,0.9-0.4c0.3-0.7,0.3-3.2,0.3-4.2V35
	c0-0.6,0-1-0.5-1.5c-0.3-0.3-0.8-0.4-1.3-0.5l-0.4,0c-0.1-0.1-0.1-0.4,0-0.5c0.9,0.1,2,0.1,2.3,0.1c0.3,0,0.7,0,0.9-0.1
	c0.4,1,2.8,3.7,3.5,4.5l2,2.2c1.4,1.6,2.4,2.7,3.4,3.7h0c0.1-0.1,0.1-0.4,0.1-0.9v-4.4c0-1,0-3.6-0.4-4.2c-0.1-0.2-0.5-0.3-1.3-0.4
	l-0.3,0c-0.1-0.1-0.1-0.5,0-0.5c0.9,0,1.6,0.1,2.4,0.1c0.9,0,1.4,0,2.1-0.1c0.2,0.1,0.2,0.4,0,0.5l-0.3,0c-0.7,0.1-1.1,0.3-1.1,0.4
	c-0.3,0.7-0.3,3.3-0.3,4.2L148.7,42.6L148.7,42.6z"/>
<path class="kh-text" d="M160.3,41.3c-0.1-0.5-0.2-0.5-0.8-0.5h-3.1c-0.5,0-0.6,0.1-0.8,0.5l-0.7,2.1c-0.3,0.9-0.5,1.5-0.5,1.7
	c0,0.2,0.1,0.4,0.6,0.4l0.7,0.1c0.1,0.1,0.1,0.4,0,0.5c-0.5,0-1.2,0-2.1-0.1c-0.7,0-1.4,0-2,0.1c-0.1-0.1-0.2-0.4,0-0.5l0.7-0.1
	c0.5,0,0.9-0.3,1.2-1c0.4-0.9,0.9-2.3,1.8-4.6l2.1-5.5c0.3-0.7,0.4-1.1,0.4-1.5c0.5-0.1,0.8-0.5,1.1-0.8c0.1,0,0.3,0,0.3,0.2
	c0.3,0.9,0.6,1.8,0.9,2.7l2.8,8.2c0.6,1.8,0.9,2.1,1.8,2.2l0.6,0.1c0.1,0.1,0.1,0.4,0,0.5c-0.8,0-1.6-0.1-2.5-0.1
	c-1,0-1.8,0-2.4,0.1c-0.2-0.1-0.2-0.4,0-0.5l0.6-0.1c0.4,0,0.7-0.2,0.7-0.4c0-0.2-0.1-0.6-0.3-1.1L160.3,41.3L160.3,41.3z
	 M156.2,39.5c-0.2,0.5-0.1,0.5,0.4,0.5h2.5c0.6,0,0.6-0.1,0.5-0.6l-1.1-3.3c-0.2-0.5-0.3-1-0.5-1.3h0c-0.1,0.1-0.3,0.6-0.5,1.2
	L156.2,39.5L156.2,39.5z"/>
<path class="kh-text" d="M168.6,35.6c0-2.1,0-2.5-1.3-2.6l-0.5,0c-0.1-0.1-0.1-0.5,0-0.5c1.2,0,1.9,0.1,2.7,0.1s1.5,0,2.5-0.1
	c0.1,0.1,0.2,0.4,0,0.5l-0.5,0c-1.2,0.1-1.3,0.4-1.3,2.6v7.1c0,1.3,0.1,1.8,0.4,2.2c0.2,0.2,0.6,0.5,2.2,0.5c1.8,0,2.2-0.1,2.5-0.3
	c0.4-0.2,0.9-1,1.4-2c0.1-0.1,0.5,0,0.5,0.1c0,0.2-0.6,2.3-0.9,2.9c-1,0-3-0.1-5.1-0.1h-1.9c-0.9,0-1.5,0-2.7,0.1
	c-0.1-0.1-0.2-0.4,0-0.5l0.6-0.1c1.2-0.1,1.2-0.4,1.2-2.6L168.6,35.6L168.6,35.6z"/>
</svg>`;

function injectBrandLogo() {
  const brand = document.querySelector('.brand');
  if (!brand || brand.querySelector('svg')) return; // no brand block, or already injected
  brand.insertAdjacentHTML('afterbegin', BRAND_LOGO_SVG);
}

// Init
document.addEventListener('DOMContentLoaded', () => {
  injectLoginModal();
  updateAuthUI();
  pbRenderLastUpdated();
});

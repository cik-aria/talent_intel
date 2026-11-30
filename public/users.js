/* Private account management. PocketBase enforces every permission and mutation. */
(() => {
  'use strict';
  const endpoint = PB_URL + '/api/talent/users';
  const $ = id => document.getElementById(id);
  const dialog = $('user-dialog'), form = $('user-form');
  const fields = {name: $('user-name'), email: $('user-email'), role: $('user-role'),
    password: $('user-password'), confirm: $('user-password-confirm'), removeEmail: $('user-remove-email')};
  const requests = new Set();
  let users = [], page = 1, totalPages = 1, allowed = false, loading = false;
  let mode = null, target = null, saving = false, generation = 0;

  const displayName = user => user.name || user.email?.split('@')[0] || user.username || 'Unnamed user';
  const roleLabel = role => role === 'admin' ? 'Admin' : role === 'user' ? 'User' : role || 'Unassigned';
  const login = () => location.replace('login.html?next=' + encodeURIComponent(location.pathname + location.search));
  function notice(message, kind = '') {
    $('users-notice').textContent = message;
    $('users-notice').className = 'users-notice' + (kind ? ' ' + kind : '');
  }
  function clearPasswords() { fields.password.value = ''; fields.confirm.value = ''; }
  function closeDialog() {
    if (dialog.open) dialog.close();
    form.reset(); clearPasswords(); $('dialog-error').textContent = '';
    $('user-target').textContent = '';
    mode = null; target = null;
  }
  function clearView() {
    generation++;
    users = []; allowed = false;
    $('users-body').replaceChildren(); $('users-count').textContent = '';
    $('users-range').textContent = ''; $('users-content').hidden = true;
    $('user-add').disabled = true; $('users-prev').disabled = true; $('users-next').disabled = true;
    closeDialog();
  }
  function denyAccess() {
    clearView(); notice('Administrator access is required to manage users.', 'error');
    const link = $('user-management-link'); if (link) link.hidden = true;
  }
  window.addEventListener('talent-auth-change', () => {
    clearView();
    for (const controller of requests) controller.abort();
  });

  async function request(path, method = 'GET', body) {
    const stamp = pbSessionStamp(), controller = new AbortController();
    requests.add(controller);
    try {
      const response = await fetch(endpoint + path, {method, cache: 'no-store', signal: controller.signal,
        headers: {'Authorization': 'Bearer ' + pbGetToken(), ...(body ? {'Content-Type': 'application/json'} : {})},
        ...(body ? {body: JSON.stringify(body)} : {})});
      if (!pbSessionIsCurrent(stamp)) return null;
      let data;
      try { data = await response.json(); } catch { data = {}; }
      if (!pbSessionIsCurrent(stamp)) return null;
      if (response.status === 401) { await pbClearAuth(); login(); return null; }
      if (!response.ok) {
        const error = new Error(data.message || 'The request could not be completed.');
        error.status = response.status; error.code = data.error; throw error;
      }
      return data;
    } catch (error) {
      if (!pbSessionIsCurrent(stamp)) return null;
      throw error;
    } finally { requests.delete(controller); }
  }
  function dateLabel(value) {
    const date = new Date(String(value || '').replace(' ', 'T'));
    return Number.isNaN(date.getTime()) ? '–' : date.toLocaleDateString('en-MY', {day: 'numeric', month: 'short', year: 'numeric'});
  }
  function cell(row, value, className = '') {
    const td = document.createElement('td'); td.textContent = value;
    if (className) td.className = className;
    row.append(td); return td;
  }
  function render(data) {
    users = data.items; page = data.page; totalPages = Math.max(1, data.totalPages);
    $('users-body').replaceChildren();
    users.forEach((user, index) => {
      const row = document.createElement('tr'); row.dataset.userId = user.id;
      cell(row, String((page - 1) * 10 + index + 1));
      const name = cell(row, '');
      const label = document.createElement('span'); label.className = 'users-name'; label.textContent = displayName(user); name.append(label);
      if (user.is_self || user.is_service) {
        const tag = document.createElement('span'); tag.className = 'users-tag'; tag.textContent = user.is_service ? 'Service account' : 'You'; name.append(tag);
      }
      cell(row, user.email || '–');
      const role = cell(row, ''); const pill = document.createElement('span');
      pill.className = 'users-role' + (user.role === 'admin' ? ' admin' : '');
      pill.textContent = roleLabel(user.role); pill.dataset.role = ''; role.append(pill);
      cell(row, user.verified ? 'Yes' : 'No'); cell(row, dateLabel(user.created));
      const actions = cell(row, ''); const group = document.createElement('div'); group.className = 'users-actions'; actions.append(group);
      for (const [action, text] of [['role', 'Edit role'], ['password', 'Set password'], ['remove', 'Remove']]) {
        const button = document.createElement('button'); button.type = 'button'; button.className = 'users-button' + (action === 'remove' ? ' users-danger' : ''); button.textContent = text;
        button.disabled = user.is_service || (['role', 'remove'].includes(action) && user.is_self);
        if (button.disabled) button.title = user.is_service ? 'Operational service account is protected.' : action === 'remove' ? 'You cannot remove your own account.' : 'You cannot change your own role.';
        button.addEventListener('click', () => openDialog(action, user)); group.append(button);
      }
      $('users-body').append(row);
    });
    if (!users.length) { const row = document.createElement('tr'); const empty = cell(row, 'No users found.'); empty.colSpan = 7; $('users-body').append(row); }
    $('users-count').textContent = data.totalItems + ' users';
    $('users-range').textContent = data.totalItems ? `${(page - 1) * 10 + 1}–${(page - 1) * 10 + users.length} of ${data.totalItems} users` : '0 users';
    $('users-prev').disabled = page <= 1; $('users-next').disabled = page >= totalPages;
    $('user-add').disabled = false; $('users-content').hidden = false;
  }
  async function loadUsers() {
    if (!pbIsLoggedIn()) { clearView(); login(); return false; }
    if (pbGetUser()?.role !== 'admin') { denyAccess(); return false; }
    const stamp = pbSessionStamp();
    clearView(); const ownGeneration = generation;
    loading = true; $('users-refresh').disabled = true;
    notice('Loading users…');
    try {
      let data = await request(`?page=${page}&perPage=10`);
      if (!data || !pbSessionIsCurrent(stamp) || ownGeneration !== generation) return false;
      if (!Array.isArray(data.items) || !Number.isInteger(data.page) || !Number.isInteger(data.totalPages) || !Number.isInteger(data.totalItems)) throw new Error('The user list response was invalid.');
      if (data.page > Math.max(1, data.totalPages) || (!data.items.length && data.page > 1)) {
        page = Math.max(1, Math.min(data.page - 1, data.totalPages || 1));
        data = await request(`?page=${page}&perPage=10`);
        if (!data || !pbSessionIsCurrent(stamp) || ownGeneration !== generation) return false;
        if (!Array.isArray(data.items) || !Number.isInteger(data.page) || !Number.isInteger(data.totalPages) || !Number.isInteger(data.totalItems)) throw new Error('The user list response was invalid.');
      }
      allowed = true; render(data); notice(''); return true;
    } catch (error) {
      if (!pbSessionIsCurrent(stamp) || ownGeneration !== generation) return false;
      if (error.status === 403) denyAccess();
      else notice('Could not load users. Refresh users to try again.', 'error');
      return false;
    } finally {
      loading = false;
      if (pbSessionIsCurrent(stamp)) $('users-refresh').disabled = false;
    }
  }
  function openDialog(action, user = null) {
    if (!allowed || loading || saving || (user?.is_service) || (['role', 'remove'].includes(action) && user?.is_self)) return;
    closeDialog(); mode = action; target = user ? {...user} : null;
    $('user-dialog-title').textContent = {create: 'Add user', role: 'Edit role', password: 'Set password', remove: 'Remove user'}[action];
    $('user-target').textContent = user ? displayName(user) + ' · ' + user.email : '';
    $('user-target').hidden = !user;
    $('user-dialog-note').textContent = action === 'create'
      ? 'Users have read access. Admins can manage accounts and update talent data. Use a password with at least 12 characters.'
      : action === 'remove'
        ? 'Removing this account is permanent. The user will no longer be able to sign in. Type the exact account email below to confirm.'
        : action === 'role'
        ? 'Admins can manage accounts and update talent data. Users have read access. After a role change, ask the user to sign out and sign in again to refresh their menu and access.'
        : 'Use at least 12 characters. Setting a password signs the affected user out of existing sessions.';
    const visible = {name: action === 'create', email: action === 'create', role: ['create', 'role'].includes(action),
      password: ['create', 'password'].includes(action), confirm: ['create', 'password'].includes(action), removeEmail: action === 'remove'};
    for (const [key, input] of Object.entries(fields)) {
      const wrapper = input.closest('label'); wrapper.hidden = !visible[key]; input.disabled = !visible[key]; input.required = visible[key];
    }
    fields.role.value = action === 'role' && ['admin', 'user'].includes(user.role) ? user.role : 'user';
    $('user-save').textContent = action === 'create' ? 'Add user' : action === 'password' ? 'Set password' : action === 'remove' ? 'Remove user' : 'Save role';
    $('user-save').classList.toggle('users-danger', action === 'remove');
    dialog.showModal();
    (action === 'create' ? fields.name : action === 'role' ? fields.role : action === 'remove' ? fields.removeEmail : fields.password).focus();
  }
  $('user-add').addEventListener('click', () => openDialog('create'));
  $('user-cancel').addEventListener('click', closeDialog);
  dialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); else closeDialog(); });
  dialog.addEventListener('close', () => { clearPasswords(); fields.removeEmail.value = ''; });
  $('users-refresh').addEventListener('click', () => { if (!loading && !saving) loadUsers(); });
  $('users-prev').addEventListener('click', () => { if (!loading && !saving && page > 1) { page--; loadUsers(); } });
  $('users-next').addEventListener('click', () => { if (!loading && !saving && page < totalPages) { page++; loadUsers(); } });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (saving || !allowed || !mode || !form.reportValidity()) return;
    if (mode === 'remove' && fields.removeEmail.value !== target.email) {
      $('dialog-error').textContent = 'Type the exact account email to confirm removal.'; fields.removeEmail.focus(); return;
    }
    if (['create', 'password'].includes(mode) && fields.password.value !== fields.confirm.value) {
      clearPasswords(); $('dialog-error').textContent = 'Passwords must match. Please enter both passwords again.'; fields.password.focus(); return;
    }
    if (['create', 'password'].includes(mode) && Array.from(fields.password.value).length < 12) {
      clearPasswords(); $('dialog-error').textContent = 'Use a password with at least 12 characters.'; fields.password.focus(); return;
    }
    if (['create', 'password'].includes(mode) && new TextEncoder().encode(fields.password.value).length > 72) {
      clearPasswords(); $('dialog-error').textContent = 'Use a shorter password; the limit is 72 UTF-8 bytes.'; fields.password.focus(); return;
    }
    const action = mode, account = target, stamp = pbSessionStamp();
    let path = '', body;
    if (action === 'create') body = {name: fields.name.value.trim(), email: fields.email.value.trim(), role: fields.role.value, password: fields.password.value, passwordConfirm: fields.confirm.value};
    else if (action === 'role') { path = `/${encodeURIComponent(account.id)}/role`; body = {role: fields.role.value, expected_role: account.role, expected_updated: account.updated}; }
    else if (action === 'remove') { path = `/${encodeURIComponent(account.id)}/remove`; body = {expected_updated: account.updated, expected_role: account.role, confirm_email: fields.removeEmail.value}; }
    else { path = `/${encodeURIComponent(account.id)}/password`; body = {password: fields.password.value, passwordConfirm: fields.confirm.value, expected_updated: account.updated}; }
    clearPasswords(); saving = true; $('user-save').disabled = true; $('user-cancel').disabled = true; $('dialog-error').textContent = '';
    try {
      const result = await request(path, 'POST', body);
      if (!result || !pbSessionIsCurrent(stamp)) return;
      if (action === 'password' && (result.outcome !== 'password_updated' || result.id !== account.id || typeof result.is_self !== 'boolean')) throw new Error('Unconfirmed password response');
      if (action === 'remove' && (result.outcome !== 'user_removed' || result.id !== account.id)) throw new Error('Unconfirmed removal response');
      if (['create', 'role'].includes(action) && (!result.item || typeof result.item.id !== 'string')) throw new Error('Unconfirmed account response');
      closeDialog();
      if (action === 'password' && result.is_self) { await pbClearAuth(); location.replace('login.html'); return; }
      const message = action === 'create' ? 'User added.' : action === 'role' ? 'Role updated. Ask this user to sign out and sign in again to refresh their menu and access.' : action === 'remove' ? 'User removed.' : 'Password updated. Existing sessions for this user are no longer valid.';
      const refreshed = await loadUsers();
      if (pbSessionIsCurrent(stamp)) notice(message + (refreshed ? '' : ' Refresh users to check the latest account details.'), refreshed ? 'success' : 'error');
    } catch (error) {
      if (!pbSessionIsCurrent(stamp)) return;
      if ((error.status === 403 && ['self_role_protected', 'self_remove_protected', 'last_admin_protected', 'service_account_protected'].includes(error.code)) || (error.status === 409 && error.code === 'user_referenced')) $('dialog-error').textContent = error.message;
      else if (error.status === 403) denyAccess();
      else if (action === 'remove' && error.status === 404 && error.code === 'user_not_found') {
        closeDialog();
        const refreshed = await loadUsers();
        if (pbSessionIsCurrent(stamp)) notice('This account no longer exists. It may have already been removed.' + (refreshed ? '' : ' Refresh users to check the latest account details.'), refreshed ? '' : 'error');
      }
      else if (error.status === 409) { clearView(); notice(error.message + ' Refresh users before trying again.', 'error'); }
      else if (error.status === 400) $('dialog-error').textContent = error.message;
      else { clearView(); notice('Could not confirm the change. Refresh users before trying again.', 'error'); }
    } finally {
      saving = false; $('user-save').disabled = false; $('user-cancel').disabled = false;
      body = null;
    }
  });
  loadUsers();
})();

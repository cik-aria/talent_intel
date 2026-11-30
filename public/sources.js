/* The list of data sources. Anyone signed in can read it; the server lets only admins change it. */
(() => {
  'use strict';
  const endpoint = PB_URL + '/api/talent/sources';
  const $ = id => document.getElementById(id);
  const PAGE_SIZE = 50, MAX_IMPORT_ROWS = 500, MAX_IMPORT_BYTES = 1024 * 1024;
  const KINDS = {company_page: 'Company page', bursa: 'Bursa filings', annual_report: 'Annual report', news: 'News',
    regulator: 'Regulator', registry: 'Registry', other: 'Other'};
  const KIND_HELP = {
    company_page: 'The general reader pulls these pages. A page added here is read on the next run.',
    other: 'Recorded in the list and shown with its pull date, but no program fetches it yet.'};
  const EXPORT_COLUMNS = ['name', 'url', 'kind', 'org_id', 'scope', 'notes', 'active', 'last_pull_at', 'last_attempt_at', 'last_pull_status', 'added_by'];
  const LF = String.fromCharCode(10), CR = String.fromCharCode(13), TAB = String.fromCharCode(9);
  // The cards above the table are filters. Each says which Type / Pulled filter it stands for.
  const CARDS = [
    {id: 'all', label: 'active sources', kind: '', pull: ''},
    {id: 'company', label: 'company pages', kind: 'company_page', pull: ''},
    {id: 'recent', label: 'pulled in the last 30 days', kind: '', pull: 'recent'},
    {id: 'never', label: 'with no pull recorded', kind: '', pull: 'never'},
    {id: 'blocked', label: 'blocked at the last attempt', kind: '', pull: 'blocked'}];
  const DAY = 86400000;
  const dialog = $('source-dialog'), form = $('source-form'), importDialog = $('import-dialog');
  const requests = new Set();
  let items = [], isAdmin = false, page = 1, loading = false, saving = false, target = null, mode = null;
  let importRows = null, importing = false;

  const login = () => location.replace('login.html?next=' + encodeURIComponent(location.pathname + location.search));
  function notice(message, kind = '') { $('sources-notice').textContent = message; $('sources-notice').className = 'users-notice' + (kind ? ' ' + kind : ''); }
  const toDate = value => { const d = new Date(String(value || '').replace(' ', 'T')); return Number.isNaN(d.getTime()) ? null : d; };
  const dateLabel = value => { const d = toDate(value); return d ? d.toLocaleDateString('en-MY', {day: 'numeric', month: 'short', year: 'numeric'}) : ''; };
  const host = url => { try { return new URL(url).host; } catch { return url; } };
  const isBlocked = item => (item.last_pull_status || '').startsWith('blocked');
  const isRecent = item => { const d = toDate(item.last_pull_at); return !!d && Date.now() - d.getTime() <= 30 * DAY; };
  const pullMatches = (item, pull) => !pull || (pull === 'recent' ? isRecent(item) : pull === 'never' ? !toDate(item.last_pull_at) : isBlocked(item));

  async function request(path = '', method = 'GET', body) {
    const stamp = pbSessionStamp(), controller = new AbortController();
    requests.add(controller);
    try {
      const response = await fetch(endpoint + path, {method, cache: 'no-store', signal: controller.signal,
        headers: {'Authorization': 'Bearer ' + pbGetToken(), ...(body ? {'Content-Type': 'application/json'} : {})},
        ...(body ? {body: JSON.stringify(body)} : {})});
      if (!pbSessionIsCurrent(stamp)) return null;
      let data; try { data = await response.json(); } catch { data = {}; }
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
  window.addEventListener('talent-auth-change', () => { for (const c of requests) c.abort(); });

  function cell(row, value, className = '') { const td = document.createElement('td'); if (value != null) td.textContent = value; if (className) td.className = className; row.append(td); return td; }
  function span(className, text) { const s = document.createElement('span'); s.className = className; s.textContent = text; return s; }

  function pullCell(td, item) {
    const when = dateLabel(item.last_pull_at);
    td.append(when ? span('sources-date', when) : span('sources-none', 'Not recorded'));
    const status = item.last_pull_status || '';
    if (!item.active) td.append(span('sources-pill off', 'Removed'));
    else if (isBlocked(item)) td.append(span('sources-pill warn', status.replace(/^blocked:\s*/, 'Blocked: ').split(' {')[0].slice(0, 80)));
  }

  /* ---------- the filtered list ---------- */
  function visible() {
    const text = $('sources-search').value.trim().toLowerCase(), kind = $('sources-kind').value, state = $('sources-state').value,
      pull = $('sources-pull').value, sort = $('sources-sort').value;
    const rows = items.filter(i => (state === 'all' || (state === 'active') === i.active) && (!kind || i.kind === kind) && pullMatches(i, pull) &&
      (!text || [i.name, i.url, i.org_id, i.notes].some(v => (v || '').toLowerCase().includes(text))));
    const time = i => { const d = toDate(i.last_pull_at); return d ? d.getTime() : null; };
    if (sort === 'name') rows.sort((a, b) => a.name.localeCompare(b.name));
    else rows.sort((a, b) => {
      const x = time(a), y = time(b);
      if (x === null && y === null) return a.name.localeCompare(b.name);
      if (x === null) return -1; if (y === null) return 1;   // never-pulled sources lead the oldest-first view
      return sort === 'oldest' ? x - y : y - x;
    });
    return rows;
  }

  function currentCard() {
    if ($('sources-search').value.trim() || $('sources-state').value !== 'active') return null;
    return CARDS.find(c => c.kind === $('sources-kind').value && c.pull === $('sources-pull').value) || null;
  }
  function renderSummary() {
    const active = items.filter(i => i.active);
    const counts = {all: active.length, company: active.filter(i => i.kind === 'company_page').length, recent: active.filter(isRecent).length,
      never: active.filter(i => !toDate(i.last_pull_at)).length, blocked: active.filter(isBlocked).length};
    const selected = currentCard();
    $('sources-summary').replaceChildren(...CARDS.map(card => {
      const li = document.createElement('li'), button = document.createElement('button'), b = document.createElement('b');
      button.type = 'button'; button.dataset.card = card.id; button.className = 'sources-card';
      button.setAttribute('aria-pressed', String(selected?.id === card.id));
      b.textContent = String(counts[card.id]); button.append(b, card.label);
      button.addEventListener('click', () => {
        const off = selected?.id === card.id && card.id !== 'all';   // a second click on a lit card clears it
        const use = off ? CARDS[0] : card;
        $('sources-search').value = ''; $('sources-state').value = 'active'; $('sources-kind').value = use.kind; $('sources-pull').value = use.pull;
        page = 1; render();
      });
      li.append(button); return li;
    }));
  }

  function render() {
    const rows = visible(), pages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
    page = Math.min(Math.max(1, page), pages);
    const first = (page - 1) * PAGE_SIZE, slice = rows.slice(first, first + PAGE_SIZE);
    $('sources-body').replaceChildren();
    slice.forEach((item, index) => {
      const row = document.createElement('tr'); row.dataset.sourceId = item.id;
      if (!item.active) row.className = 'sources-row-removed';
      cell(row, String(first + index + 1), 'sources-number');
      const name = cell(row, null);
      name.append(span('sources-name', item.name));
      const sub = [item.org_id, item.scope && item.kind === 'company_page' ? 'covers ' + item.scope : '', item.puller ? 'pulled by ' + item.puller : ''].filter(Boolean).join(' · ');
      if (sub) name.append(span('sources-sub', sub));
      if (item.notes) name.append(span('sources-sub', item.notes));
      cell(row, KINDS[item.kind] || item.kind);
      const address = cell(row, null);
      if (/^https?:\/\//i.test(item.url) && !item.url.includes('/rss/search')) {
        const a = document.createElement('a'); a.className = 'sources-url'; a.href = item.url; a.target = '_blank'; a.rel = 'noopener noreferrer';
        a.textContent = host(item.url) + (new URL(item.url).pathname.replace(/\/$/, '')).slice(0, 60); a.title = item.url; address.append(a);
      } else address.append(span('sources-url', item.url));
      pullCell(cell(row, null), item);
      cell(row, item.added_by === 'seed' ? 'Initial list' : (item.added_by || '–'));
      if (isAdmin) {
        const actions = cell(row, null); const group = document.createElement('div'); group.className = 'sources-actions'; actions.append(group);
        const iconButton = (icon, text, className, onClick) => {
          const b = document.createElement('button'); b.type = 'button'; b.className = 'users-button' + className;
          const i = document.createElement('i'); i.className = 'ph ' + icon; i.setAttribute('aria-hidden', 'true');
          b.append(i, ' ' + text); b.setAttribute('aria-label', text + ' ' + item.name); b.addEventListener('click', onClick); return b;
        };
        group.append(iconButton('ph-pencil-simple', 'Edit', '', () => openDialog('edit', item)),
          item.active ? iconButton('ph-trash', 'Remove', ' users-danger', () => openDialog('remove', item))
            : iconButton('ph-arrow-counter-clockwise', 'Restore', '', () => openDialog('restore', item)));
      }
      $('sources-body').append(row);
    });
    if (!slice.length) { const row = document.createElement('tr'); const td = cell(row, 'No sources match.'); td.colSpan = isAdmin ? 7 : 6; $('sources-body').append(row); }
    $('sources-count').textContent = items.filter(i => i.active).length + ' active';
    $('sources-range').textContent = rows.length ? `${first + 1}–${first + slice.length} of ${rows.length} sources` : '0 sources';
    $('sources-prev').disabled = page <= 1; $('sources-next').disabled = page >= pages;
    $('sources-export').disabled = !rows.length;
    renderSummary();
  }

  async function load() {
    if (!pbIsLoggedIn()) { login(); return false; }
    const stamp = pbSessionStamp();
    isAdmin = pbGetUser()?.role === 'admin';
    $('source-add').hidden = !isAdmin; $('sources-import').hidden = !isAdmin;
    for (const el of document.querySelectorAll('.sources-admin-col')) el.hidden = !isAdmin;
    loading = true; $('sources-refresh').disabled = true; notice('Loading sources…');
    try {
      const data = await request();
      if (!data || !pbSessionIsCurrent(stamp)) return false;
      if (!Array.isArray(data.items)) throw new Error('The sources response was invalid.');
      items = data.items; $('sources-content').hidden = false; notice(''); render(); return true;
    } catch (error) {
      if (!pbSessionIsCurrent(stamp)) return false;
      $('sources-content').hidden = true;
      notice(error.status === 404 ? 'The sources list is not switched on for this database yet.' : 'Could not load sources. Refresh to try again.', 'error');
      return false;
    } finally { loading = false; if (pbSessionIsCurrent(stamp)) $('sources-refresh').disabled = false; }
  }

  /* ---------- CSV ---------- */
  // A spreadsheet runs a cell that starts with = + - @ as a formula, so those cells get a leading apostrophe on export.
  function csvCell(value) {
    let text = value == null ? '' : String(value);
    if (text && ['=', '+', '-', '@', TAB, CR].includes(text[0])) text = "'" + text;
    return /[",;\r\n]/.test(text) ? '"' + text.replaceAll('"', '""') + '"' : text;
  }
  function toCsv(rows) {
    const lines = [EXPORT_COLUMNS.join(',')];
    for (const item of rows) lines.push(EXPORT_COLUMNS.map(column => csvCell(column === 'active' ? (item.active ? 'yes' : 'no') : item[column])).join(','));
    return '﻿' + lines.join(CR + LF) + CR + LF;   // the BOM makes Excel read it as UTF-8
  }
  function download(name, text) {
    const url = URL.createObjectURL(new Blob([text], {type: 'text/csv;charset=utf-8'}));
    const a = document.createElement('a'); a.href = url; a.download = name; document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function parseCsv(text) {
    if (text.charCodeAt(0) === 0xFEFF) text = text.slice(1);
    const firstLine = text.split(LF, 1)[0];
    const delimiter = (firstLine.match(/;/g) || []).length > (firstLine.match(/,/g) || []).length ? ';' : ',';
    const rows = []; let row = [], field = '', quoted = false;
    for (let i = 0; i < text.length; i++) {
      const ch = text[i];
      if (quoted) {
        if (ch === '"' && text[i + 1] === '"') { field += '"'; i++; }
        else if (ch === '"') quoted = false;
        else field += ch;
      } else if (ch === '"' && field === '') quoted = true;
      else if (ch === delimiter) { row.push(field); field = ''; }
      else if (ch === LF || ch === CR) {
        if (ch === CR && text[i + 1] === LF) i++;
        row.push(field); field = ''; rows.push(row); row = [];
      } else field += ch;
    }
    if (quoted) throw new Error('The file has a quoted value that never closes.');
    if (field !== '' || row.length) { row.push(field); rows.push(row); }
    return rows.filter(r => r.some(v => v.trim() !== ''));
  }
  const unformula = value => (value.length > 1 && value[0] === "'" && ['=', '+', '-', '@'].includes(value[1])) ? value.slice(1) : value;
  /* Turn parsed CSV into the rows the server expects. Returns {rows, lineOf, problem}. */
  function importPayload(table) {
    const header = table[0].map(h => h.trim().toLowerCase());
    for (const need of ['name', 'url', 'kind']) if (!header.includes(need)) return {problem: `The file needs a "${need}" column. Columns: name, url, kind, org_id, scope, notes.`};
    const at = name => header.indexOf(name);
    const rows = [], lineOf = [];
    table.slice(1).forEach((cells, i) => {
      const get = name => at(name) < 0 ? '' : unformula((cells[at(name)] || '').trim());
      const kind = get('kind').toLowerCase().replaceAll(' ', '_');
      let scope = get('scope').toLowerCase();
      if (kind === 'company_page' && !scope) scope = 'both';
      rows.push({name: get('name'), url: get('url'), kind, org_id: get('org_id'), scope: kind === 'company_page' ? scope : '', notes: get('notes')});
      lineOf.push(i + 2);
    });
    if (!rows.length) return {problem: 'The file has a header but no rows.'};
    if (rows.length > MAX_IMPORT_ROWS) return {problem: `The file has ${rows.length} rows; import up to ${MAX_IMPORT_ROWS} at a time.`};
    return {rows, lineOf};
  }

  function exportCsv() {
    const rows = visible();
    if (!rows.length) return;
    download(`sources-${new Date().toISOString().slice(0, 10)}.csv`, toCsv(rows));
    notice(`Exported ${rows.length} ${rows.length === 1 ? 'source' : 'sources'} matching the filters now set, across all pages.`, 'success');
  }

  function clearImportResult() {
    importRows = null; $('import-result').replaceChildren(); $('import-error').textContent = '';
    $('import-confirm').disabled = true; $('import-confirm').textContent = 'Import';
  }
  function resetImport() { $('import-file').value = ''; clearImportResult(); }
  function closeImport() { if (importDialog.open) importDialog.close(); resetImport(); }
  function showImportResult(report, lineOf, dry) {
    const box = $('import-result'); box.replaceChildren();
    const summary = document.createElement('p'); summary.className = 'import-summary';
    summary.textContent = dry
      ? `${report.added} ${report.added === 1 ? 'source' : 'sources'} can be added; ${report.rejected} will be skipped.`
      : `${report.added} added; ${report.rejected} skipped.`;
    box.append(summary);
    const bad = report.results.filter(r => r.status === 'rejected');
    if (bad.length) {
      const list = document.createElement('ul'); list.className = 'import-problems';
      for (const r of bad.slice(0, 30)) { const li = document.createElement('li'); li.textContent = `Line ${lineOf[r.row]}: ${r.message}`; list.append(li); }
      if (bad.length > 30) { const li = document.createElement('li'); li.textContent = `…and ${bad.length - 30} more.`; list.append(li); }
      box.append(list);
    }
  }
  async function chooseImportFile() {
    clearImportResult();
    const file = $('import-file').files[0];
    if (!file) return;
    if (file.size > MAX_IMPORT_BYTES) { $('import-error').textContent = 'The file is larger than 1 MB.'; return; }
    try {
      const parsed = importPayload(parseCsv(await file.text()));
      if (parsed.problem) { $('import-error').textContent = parsed.problem; return; }
      const stamp = pbSessionStamp();
      const report = await request('/import', 'POST', {rows: parsed.rows, dry_run: true});
      if (!report || !pbSessionIsCurrent(stamp)) return;
      importRows = {rows: parsed.rows, lineOf: parsed.lineOf};
      showImportResult(report, parsed.lineOf, true);
      $('import-confirm').disabled = report.added === 0;
      $('import-confirm').textContent = report.added ? `Import ${report.added} ${report.added === 1 ? 'source' : 'sources'}` : 'Nothing to import';
    } catch (error) {
      $('import-error').textContent = error.status === 403 ? 'Administrator access is required to import.' : (error.message || 'The file could not be read.');
    }
  }
  async function confirmImport() {
    if (importing || !importRows) return;
    importing = true; $('import-confirm').disabled = true; $('import-cancel').disabled = true; $('import-error').textContent = '';
    const stamp = pbSessionStamp(), {rows, lineOf} = importRows;
    try {
      const report = await request('/import', 'POST', {rows, dry_run: false});
      if (!report || !pbSessionIsCurrent(stamp)) return;
      closeImport();
      const refreshed = await load();
      if (pbSessionIsCurrent(stamp)) notice(`Import finished: ${report.added} added, ${report.rejected} skipped.` + (refreshed ? '' : ' Refresh to see the latest list.'), refreshed ? 'success' : 'error');
    } catch (error) {
      if (pbSessionIsCurrent(stamp)) $('import-error').textContent = error.message || 'The import could not be completed.';
    } finally { importing = false; $('import-cancel').disabled = false; }
  }

  /* ---------- add / remove / restore ---------- */
  function syncKindFields() {
    const company = $('source-kind').value === 'company_page';
    $('field-source-org').hidden = !company; $('field-source-scope').hidden = !company;
    $('source-org').disabled = !company; $('source-scope').disabled = !company; $('source-org').required = company;
    $('source-kind-help').textContent = KIND_HELP[company ? 'company_page' : 'other'];
  }
  function closeDialog() { if (dialog.open) dialog.close(); form.reset(); $('source-dialog-error').textContent = ''; mode = null; target = null; syncKindFields(); }
  function openDialog(action, item = null) {
    if (!isAdmin || loading || saving) return;
    closeDialog(); mode = action; target = item ? {...item} : null;
    const adding = action === 'add', editing = action === 'edit', fields = adding || editing;
    $('source-dialog-title').textContent = adding ? 'Add source' : editing ? 'Edit source' : action === 'remove' ? 'Remove source' : 'Restore source';
    $('source-target').hidden = fields; $('source-target').textContent = item && !fields ? item.name + ' · ' + item.url : '';
    $('source-dialog-note').textContent = adding
      ? 'The address is checked on the server. A page already in the list, or removed earlier, is refused.'
      : editing
        ? 'Changing the address starts a new pull record, because the old date belongs to the old address. Any other change keeps it.'
        : action === 'remove'
        ? 'This source stops being read. Its record and the evidence that cites it are kept, and you can restore it later.'
        : 'This source will be read again from the next run.';
    $('source-fields').hidden = !fields; $('source-kind-help').hidden = !fields;
    for (const el of form.querySelectorAll('#source-fields input, #source-fields select')) el.disabled = !fields;
    if (editing) {
      $('source-name').value = item.name; $('source-url').value = item.url; $('source-kind').value = item.kind;
      $('source-org').value = item.org_id || ''; $('source-scope').value = item.scope || 'both'; $('source-notes').value = item.notes || '';
    }
    if (fields) syncKindFields();
    $('source-save').textContent = adding ? 'Add source' : editing ? 'Save changes' : action === 'remove' ? 'Remove source' : 'Restore source';
    $('source-save').classList.toggle('users-danger', action === 'remove');
    dialog.showModal(); (fields ? $('source-name') : $('source-save')).focus();
  }

  for (const [value, label] of Object.entries(KINDS)) {
    for (const select of [$('sources-kind'), $('source-kind')]) { const o = document.createElement('option'); o.value = value; o.textContent = label; select.append(o); }
  }
  $('source-kind').addEventListener('change', syncKindFields);
  $('source-add').addEventListener('click', () => openDialog('add'));
  $('source-cancel').addEventListener('click', closeDialog);
  dialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); else closeDialog(); });
  $('sources-refresh').addEventListener('click', () => { if (!loading && !saving) load(); });
  for (const id of ['sources-kind', 'sources-state', 'sources-pull', 'sources-sort']) $(id).addEventListener('change', () => { page = 1; render(); });
  $('sources-search').addEventListener('input', () => { page = 1; render(); });
  $('sources-prev').addEventListener('click', () => { page--; render(); });
  $('sources-next').addEventListener('click', () => { page++; render(); });
  $('sources-export').addEventListener('click', exportCsv);
  $('sources-import').addEventListener('click', () => { if (isAdmin && !loading && !saving) { resetImport(); importDialog.showModal(); $('import-file').focus(); } });
  $('import-file').addEventListener('change', chooseImportFile);
  $('import-cancel').addEventListener('click', closeImport);
  $('import-confirm').addEventListener('click', confirmImport);
  $('import-template').addEventListener('click', () => download('sources-template.csv',
    '﻿name,url,kind,org_id,scope,notes' + CR + LF + 'Example company board page,https://www.example.com.my/board,company_page,ORG00001,board,' + CR + LF));
  importDialog.addEventListener('cancel', event => { if (importing) event.preventDefault(); else closeImport(); });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (saving || !isAdmin || !mode || !form.reportValidity()) return;
    const action = mode, item = target, stamp = pbSessionStamp();
    const company = $('source-kind').value === 'company_page';
    let path = '', body;
    if (action === 'add' || action === 'edit') {
      body = {name: $('source-name').value.trim(), url: $('source-url').value.trim(), kind: $('source-kind').value,
        org_id: company ? $('source-org').value.trim() : '', scope: company ? $('source-scope').value : '', notes: $('source-notes').value.trim()};
      if (action === 'edit') { path = `/${encodeURIComponent(item.id)}/edit`; body.expected_updated = item.updated; }
    } else { path = `/${encodeURIComponent(item.id)}/${action === 'remove' ? 'disable' : 'restore'}`; body = {expected_updated: item.updated}; }
    saving = true; $('source-save').disabled = true; $('source-cancel').disabled = true; $('source-dialog-error').textContent = '';
    try {
      const result = await request(path, 'POST', body);
      if (!result || !pbSessionIsCurrent(stamp)) return;
      if (!result.item || typeof result.item.id !== 'string') throw new Error('Unconfirmed source response');
      closeDialog();
      const refreshed = await load();
      if (pbSessionIsCurrent(stamp)) notice((action === 'add' ? 'Source added.' : action === 'edit' ? 'Source updated.' : action === 'remove' ? 'Source removed.' : 'Source restored.') +
        (refreshed ? '' : ' Refresh to see the latest list.'), refreshed ? 'success' : 'error');
    } catch (error) {
      if (!pbSessionIsCurrent(stamp)) return;
      if (error.status === 403 && error.code === 'admin_required') { closeDialog(); isAdmin = false; await load(); notice('Administrator access is required to change sources.', 'error'); }
      else if (error.status === 409 && error.code === 'source_changed') { closeDialog(); await load(); notice(error.message, 'error'); }
      else if (error.status === 400 || error.status === 409) $('source-dialog-error').textContent = error.message;
      else { closeDialog(); notice('Could not confirm the change. Refresh before trying again.', 'error'); }
    } finally { saving = false; $('source-save').disabled = false; $('source-cancel').disabled = false; body = null; }
  });
  load();
})();

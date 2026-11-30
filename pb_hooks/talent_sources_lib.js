/** Private route implementation. Reading needs any signed-in account; changing needs a current admin. */
const KINDS = ['company_page', 'bursa', 'annual_report', 'news', 'regulator', 'registry', 'other'];
const SCOPES = ['board', 'management', 'both'];
const COLLECTION = 'data_sources';

function fail(status, code, message) {
  const error = new Error(message);
  error.status = status;
  error.code = code;
  throw error;
}

function authorize(info, dao, needAdmin) {
  if (!info.authRecord) {
    if (info.admin) fail(403, 'named_account_required', 'Sign in with an application account.');
    fail(401, 'authentication_required', 'Please sign in.');
  }
  if (info.authRecord.collection().name !== 'users') fail(403, 'account_required', 'Sign in with an application account.');
  let current;
  try { current = dao.findRecordById('users', info.authRecord.id); }
  catch (_) { fail(401, 'authentication_required', 'Please sign in again.'); }
  if (needAdmin && current.getString('role') !== 'admin') fail(403, 'admin_required', 'Administrator access is required.');
  return current;
}

function exact(data, keys) {
  if (!data || typeof data !== 'object' || Array.isArray(data) ||
      Object.keys(data).length !== keys.length || keys.some(key => !Object.prototype.hasOwnProperty.call(data, key))) {
    fail(400, 'invalid_fields', 'The request contains missing or unsupported fields.');
  }
}

/** Same rules as canonical_url() in talent_ingest/data_sources.py. goja has no URL class, so parse by hand. */
function canonicalUrl(value) {
  const text = typeof value === 'string' ? value.trim() : '';
  const bad = () => fail(400, 'invalid_url', 'Enter a public web address starting with http:// or https://, up to 500 characters, with no spaces.');
  if (!text || text.length > 500 || /\s/.test(text)) bad();
  const m = /^(https?):\/\/([^\/?#]*)([^?#]*)(\?[^#]*)?(#.*)?$/i.exec(text);
  if (!m) bad();
  const authority = m[2];
  if (authority.indexOf('@') >= 0) fail(400, 'invalid_url', 'The address must not carry a login.');
  const hp = /^([^:\[\]]+)(?::(\d{1,5}))?$/.exec(authority);
  if (!hp) bad();
  const host = hp[1].toLowerCase().replace(/\.+$/, '');
  if (!host || host.indexOf('.') < 0 || /(^|\.)(localhost|local|internal|lan|home|corp)$/.test(host) || /^[\d.]+$/.test(host) ||
      !/^[a-z0-9.-]+$/.test(host)) {
    fail(400, 'invalid_url', 'Use a public website name, not an internal or numeric address.');
  }
  const port = hp[2] && hp[2] !== '80' && hp[2] !== '443' ? ':' + hp[2] : '';
  const path = m[3].replace(/\/+$/, '');
  const query = m[4] && m[4].length > 1 ? m[4] : '';
  return host + port + path + query;
}

function text(value, max, code, label) {
  if (typeof value !== 'string' || value.trim().length > max) fail(400, code, label + ' is too long or not text.');
  return value.trim();
}

function dto(record) {
  const exported = JSON.parse(JSON.stringify(record.publicExport()));
  return {
    id: record.id,
    name: record.getString('name'),
    url: record.getString('url'),
    kind: record.getString('kind'),
    org_id: record.getString('org_id'),
    scope: record.getString('scope'),
    puller: record.getString('puller'),
    notes: record.getString('notes'),
    active: record.getBool('active'),
    added_by: record.getString('added_by'),
    disabled_by: record.getString('disabled_by'),
    created: exported.created,
    updated: exported.updated,
    last_pull_at: exported.last_pull_at || '',
    last_attempt_at: exported.last_attempt_at || '',
    last_pull_status: record.getString('last_pull_status'),
  };
}

function list(app, info) {
  const dao = app.dao();
  authorize(info, dao, false);
  const records = dao.findRecordsByFilter(COLLECTION, 'id != ""', 'name,id', 5000, 0);
  return {totalItems: records.length, items: records.map(dto)};
}

/** Check one new source without touching the database. Returns the values to store. */
function checkNew(data) {
  exact(data, ['name', 'url', 'kind', 'org_id', 'scope', 'notes']);
  const name = text(data.name, 200, 'invalid_name', 'The name');
  const notes = text(data.notes, 500, 'invalid_notes', 'The note');
  const orgId = text(data.org_id, 100, 'invalid_org', 'The organisation id');
  if (!name) fail(400, 'invalid_name', 'Enter a name for the source.');
  if (KINDS.indexOf(data.kind) < 0) fail(400, 'invalid_kind', 'Choose a source type from the list.');
  const key = canonicalUrl(data.url);
  let scope = '';
  if (data.kind === 'company_page') {
    if (!orgId) fail(400, 'organisation_required', 'A company page needs the organisation id it belongs to.');
    if (SCOPES.indexOf(data.scope) < 0) fail(400, 'invalid_scope', 'Choose board, management or both.');
    scope = data.scope;
  } else if (data.scope !== '') {
    fail(400, 'invalid_scope', 'Only a company page has a board or management scope.');
  }
  return {name: name, notes: notes, orgId: orgId, key: key, scope: scope, kind: data.kind, url: data.url.trim()};
}

/** The database half of adding: organisation exists, address not listed. Saves unless dryRun. */
function insertNew(dao, actor, v, dryRun) {
  if (v.orgId) {
    try { dao.findFirstRecordByData('organisations', 'org_id', v.orgId); }
    catch (_) { fail(400, 'unknown_organisation', 'That organisation id is not in the database.'); }
  }
  const same = dao.findRecordsByFilter(COLLECTION, 'url_key = {:key}', '', 1, 0, {key: v.key});
  if (same.length) {
    const active = same[0].getBool('active');
    fail(409, active ? 'source_exists' : 'source_disabled',
      active ? 'This address is already in the list.' : 'This address was removed earlier. Restore it instead.');
  }
  if (dryRun) return null;
  const record = new Record(dao.findCollectionByNameOrId(COLLECTION));
  record.set('name', v.name);
  record.set('url', v.url);
  record.set('url_key', v.key);
  record.set('kind', v.kind);
  record.set('org_id', v.orgId);
  record.set('scope', v.scope);
  record.set('exclude_sections', []);
  record.set('notes', v.notes);
  record.set('puller', '');
  record.set('active', true);
  record.set('added_by', actor.getString('email'));
  dao.saveRecord(record);
  return dto(record);
}

function add(app, info) {
  const v = checkNew(info.data);
  let result;
  app.dao().runInTransaction(dao => {
    result = insertNew(dao, authorize(info, dao, true), v, false);
  });
  console.log(JSON.stringify({event: 'talent_source_added', actor_id: info.authRecord.id, target_id: result.id, kind: v.kind}));
  return {item: result};
}

const MAX_IMPORT = 500;

/** Import rows from a CSV the browser parsed. Each row stands alone: a bad row is reported, the rest still go in.
 *  dry_run=true reports what would happen and writes nothing. Duplicates inside the file are caught too. */
function importRows(app, info) {
  const data = info.data;
  exact(data, ['rows', 'dry_run']);
  if (!Array.isArray(data.rows) || data.rows.length < 1 || data.rows.length > MAX_IMPORT || typeof data.dry_run !== 'boolean') {
    fail(400, 'invalid_import', 'Send between 1 and ' + MAX_IMPORT + ' rows.');
  }
  const results = [];
  let added = 0;
  app.dao().runInTransaction(dao => {
    const actor = authorize(info, dao, true);
    const seen = {};
    data.rows.forEach((row, index) => {
      try {
        const v = checkNew(row);
        if (seen[v.key]) fail(409, 'repeated_in_file', 'This address appears more than once in the file.');
        seen[v.key] = true;
        insertNew(dao, actor, v, data.dry_run);
        results.push({row: index, status: data.dry_run ? 'would_add' : 'added'});
        added++;
      } catch (error) {
        const status = Number(error.status);
        if (!status || status >= 500) throw error;
        results.push({row: index, status: 'rejected', error: error.code || 'invalid', message: error.message});
      }
    });
  });
  console.log(JSON.stringify({event: 'talent_sources_imported', actor_id: info.authRecord.id, rows: data.rows.length,
    added: data.dry_run ? 0 : added, dry_run: data.dry_run}));
  return {dry_run: data.dry_run, added: added, rejected: data.rows.length - added, results: results};
}

/** Change a source's name, address, type, organisation, scope or note. A new address starts with no pull record. */
function edit(app, info, id) {
  const data = info.data;
  exact(data, ['name', 'url', 'kind', 'org_id', 'scope', 'notes', 'expected_updated']);
  if (!/^[a-z0-9]{15}$/.test(id || '')) fail(400, 'invalid_source', 'Invalid source.');
  if (typeof data.expected_updated !== 'string' || !data.expected_updated) fail(400, 'invalid_baseline', 'Refresh the list and try again.');
  const v = checkNew({name: data.name, url: data.url, kind: data.kind, org_id: data.org_id, scope: data.scope, notes: data.notes});
  let result;
  app.dao().runInTransaction(dao => {
    authorize(info, dao, true);
    let record;
    try { record = dao.findRecordById(COLLECTION, id); }
    catch (_) { fail(404, 'source_not_found', 'The source was not found.'); }
    const exported = JSON.parse(JSON.stringify(record.publicExport()));
    if (exported.updated !== data.expected_updated) fail(409, 'source_changed', 'This source changed. Refresh the list before trying again.');
    if (v.orgId) {
      try { dao.findFirstRecordByData('organisations', 'org_id', v.orgId); }
      catch (_) { fail(400, 'unknown_organisation', 'That organisation id is not in the database.'); }
    }
    const moved = v.key !== record.getString('url_key');
    if (moved) {
      const same = dao.findRecordsByFilter(COLLECTION, 'url_key = {:key}', '', 1, 0, {key: v.key});
      if (same.length) fail(409, same[0].getBool('active') ? 'source_exists' : 'source_disabled',
        same[0].getBool('active') ? 'This address is already in the list.' : 'This address was removed earlier. Restore it instead.');
    }
    record.set('name', v.name);
    record.set('url', v.url);
    record.set('url_key', v.key);
    record.set('kind', v.kind);
    record.set('org_id', v.orgId);
    record.set('scope', v.scope);
    record.set('notes', v.notes);
    if (moved) {
      // The old address's pull record says nothing about the new one.
      record.set('last_pull_at', '');
      record.set('last_attempt_at', '');
      record.set('last_pull_status', '');
    }
    dao.saveRecord(record);
    result = dto(record);
  });
  console.log(JSON.stringify({event: 'talent_source_edited', actor_id: info.authRecord.id, target_id: id}));
  return {item: result};
}

function toggle(app, info, id, makeActive) {
  const data = info.data;
  exact(data, ['expected_updated']);
  if (!/^[a-z0-9]{15}$/.test(id || '')) fail(400, 'invalid_source', 'Invalid source.');
  if (typeof data.expected_updated !== 'string' || !data.expected_updated) fail(400, 'invalid_baseline', 'Refresh the list and try again.');
  let result;
  app.dao().runInTransaction(dao => {
    const actor = authorize(info, dao, true);
    let record;
    try { record = dao.findRecordById(COLLECTION, id); }
    catch (_) { fail(404, 'source_not_found', 'The source was not found.'); }
    const exported = JSON.parse(JSON.stringify(record.publicExport()));
    if (exported.updated !== data.expected_updated) fail(409, 'source_changed', 'This source changed. Refresh the list before trying again.');
    if (record.getBool('active') !== makeActive) {
      record.set('active', makeActive);
      record.set('disabled_by', makeActive ? '' : actor.getString('email'));
      dao.saveRecord(record);
    }
    result = dto(record);
  });
  console.log(JSON.stringify({event: makeActive ? 'talent_source_restored' : 'talent_source_disabled',
    actor_id: info.authRecord.id, target_id: id}));
  return {item: result};
}

exports.handle = function(c, app, action) {
  c.response().header().set('Cache-Control', 'no-store');
  try {
    const info = $apis.requestInfo(c);
    const result = action === 'list' ? list(app, info)
      : action === 'add' ? add(app, info)
        : action === 'import' ? importRows(app, info)
        : action === 'edit' ? edit(app, info, c.pathParam('id'))
        : toggle(app, info, c.pathParam('id'), action === 'restore');
    return c.json(action === 'add' ? 201 : 200, result);
  } catch (error) {
    const status = Number(error.status) || 500;
    return c.json(status, {error: error.code || 'sources_failed',
      message: status < 500 ? error.message : 'The sources request could not be completed.'});
  }
};

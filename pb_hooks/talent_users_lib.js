/** Private route implementation. Do not return or log auth-record internals. */
function fail(status, code, message) {
  const error = new Error(message);
  error.status = status;
  error.code = code;
  throw error;
}

function isService(record) {
  const email = record.getString('email').toLowerCase();
  const configured = $os.getenv('TALENT_SERVICE_USER_EMAILS');
  const reserved = ('agent@example.com,service@example.com,' + (configured || ''))
    .split(',').map(value => value.trim().toLowerCase()).filter(Boolean);
  return record.getString('username').toLowerCase() === 'service' || reserved.includes(email);
}

function dto(record, actorId) {
  const exported = JSON.parse(JSON.stringify(record.publicExport()));
  return {
    id: record.id,
    name: record.getString('name'),
    email: record.getString('email'),
    username: record.getString('username'),
    role: record.getString('role'),
    verified: record.getBool('verified'),
    created: exported.created,
    updated: exported.updated,
    is_self: record.id === actorId,
    is_service: isService(record),
  };
}

function authorize(info, dao) {
  if (!info.authRecord) {
    if (info.admin) fail(403, 'named_admin_required', 'Sign in with an application administrator account.');
    fail(401, 'authentication_required', 'Please sign in.');
  }
  if (info.authRecord.collection().name !== 'users') {
    fail(403, 'admin_required', 'Administrator access is required.');
  }
  let current;
  try { current = dao.findRecordById('users', info.authRecord.id); }
  catch (_) { fail(401, 'authentication_required', 'Please sign in again.'); }
  if (current.getString('role') !== 'admin') fail(403, 'admin_required', 'Administrator access is required.');
  return current;
}

function exact(data, keys) {
  if (!data || typeof data !== 'object' || Array.isArray(data) ||
      Object.keys(data).length !== keys.length || keys.some(key => !Object.prototype.hasOwnProperty.call(data, key))) {
    fail(400, 'invalid_fields', 'The request contains missing or unsupported fields.');
  }
}

function password(data) {
  let bytes = 0;
  if (typeof data.password === 'string' && data.password.length <= 72) {
    try { bytes = encodeURIComponent(data.password).replace(/%[A-F\d]{2}/gi, 'x').length; }
    catch (_) { /* Reject malformed Unicode instead of passing it to bcrypt. */ }
  }
  if (typeof data.password !== 'string' || data.password.length > 72 || Array.from(data.password).length < 12 || bytes < 12 || bytes > 72 ||
      typeof data.passwordConfirm !== 'string' || data.password !== data.passwordConfirm) {
    fail(400, 'invalid_password', 'Use matching passwords of at least 12 characters and no more than 72 UTF-8 bytes.');
  }
}

function role(value) {
  if (value !== 'admin' && value !== 'user') fail(400, 'invalid_role', 'Choose Admin or User.');
}

function targetRecord(dao, id) {
  if (!/^[a-z0-9]{15}$/.test(id || '')) fail(400, 'invalid_user', 'Invalid user account.');
  let record;
  try { record = dao.findRecordById('users', id); }
  catch (_) { fail(404, 'user_not_found', 'The user account was not found.'); }
  if (isService(record)) fail(403, 'service_account_protected', 'Operational service accounts are managed outside this screen.');
  return record;
}

function baseline(record, data, withRole) {
  if (typeof data.expected_updated !== 'string' || !data.expected_updated ||
      (withRole && typeof data.expected_role !== 'string')) {
    fail(400, 'invalid_baseline', 'Refresh the user list and try again.');
  }
  const exported = JSON.parse(JSON.stringify(record.publicExport()));
  if (data.expected_updated !== exported.updated || (withRole && data.expected_role !== record.getString('role'))) {
    fail(409, 'user_changed', 'This account changed. Refresh the user list before trying again.');
  }
}

function list(c, app, info) {
  const dao = app.dao();
  const actor = authorize(info, dao);
  const pageValue = c.queryParam('page') || '1';
  const sizeValue = c.queryParam('perPage') || '10';
  if (!/^\d+$/.test(pageValue) || !/^\d+$/.test(sizeValue)) fail(400, 'invalid_pagination', 'Invalid page number or page size.');
  const page = Number(pageValue), perPage = Number(sizeValue);
  if (!Number.isSafeInteger(page) || page < 1 || page > 100000 || !Number.isSafeInteger(perPage) || perPage < 1 || perPage > 50) {
    fail(400, 'invalid_pagination', 'Invalid page number or page size.');
  }
  const count = new DynamicModel({total: 0});
  dao.db().newQuery('SELECT COUNT(*) AS total FROM users').one(count);
  const records = dao.findRecordsByFilter('users', 'id != ""', 'name,email,id', perPage, (page - 1) * perPage);
  return {page, perPage, totalItems: count.total, totalPages: Math.max(1, Math.ceil(count.total / perPage)),
    items: records.map(record => dto(record, actor.id))};
}

function create(app, info) {
  const data = info.data;
  exact(data, ['name', 'email', 'role', 'password', 'passwordConfirm']);
  role(data.role); password(data);
  if (typeof data.name !== 'string' || !data.name.trim() || data.name.trim().length > 150 ||
      typeof data.email !== 'string' || data.email.length > 254 || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(data.email.trim())) {
    fail(400, 'invalid_account', 'Enter a name and a valid email address.');
  }
  let result;
  app.dao().runInTransaction(dao => {
    const actor = authorize(info, dao);
    const record = new Record(dao.findCollectionByNameOrId('users'));
    const form = new RecordUpsertForm(app, record);
    form.setDao(dao);
    form.setFullManageAccess(true);
    form.loadData({name: data.name.trim(), email: data.email.trim().toLowerCase(), role: data.role,
      password: data.password, passwordConfirm: data.passwordConfirm});
    try { form.submit(); }
    catch (_) { fail(400, 'account_validation_failed', 'The account could not be created. Check the email address and account details.'); }
    result = dto(record, actor.id);
  });
  console.log(JSON.stringify({event: 'talent_user_created', actor_id: info.authRecord.id, target_id: result.id, role: result.role}));
  return {item: result};
}

function change(app, info, id, action) {
  const data = info.data;
  if (action === 'role') {
    exact(data, ['role', 'expected_role', 'expected_updated']); role(data.role);
  } else {
    exact(data, ['password', 'passwordConfirm', 'expected_updated']); password(data);
  }
  let result, previousRole;
  app.dao().runInTransaction(dao => {
    // A concurrent demotion must take effect before this request can mutate another account.
    const actor = authorize(info, dao);
    const record = targetRecord(dao, id);
    baseline(record, data, action === 'role');
    previousRole = record.getString('role');
    if (action === 'role') {
      if (record.id === actor.id && data.role !== previousRole) {
        fail(403, 'self_role_protected', 'You cannot change your own role.');
      }
      if (previousRole === 'admin' && data.role !== 'admin') {
        const humans = dao.findRecordsByFilter('users', 'role = "admin"', '', 0, 0).filter(user => !isService(user));
        if (humans.length <= 1) fail(403, 'last_admin_protected', 'At least one human administrator must remain.');
      }
      if (data.role !== previousRole) {
        record.set('role', data.role);
        dao.saveRecord(record);
      }
      result = {item: dto(record, actor.id)};
    } else {
      // Record.setPassword rotates tokenKey and clears lastResetSentAt in PB0.22.14.
      // The API accepts only password fields; existing role/name/email stay untouched.
      record.setPassword(data.password);
      dao.saveRecord(record);
      result = {id: record.id, outcome: 'password_updated', is_self: record.id === actor.id};
    }
  });
  console.log(JSON.stringify({event: action === 'role' ? 'talent_user_role_changed' : 'talent_user_password_set',
    actor_id: info.authRecord.id, target_id: id, from_role: previousRole,
    to_role: action === 'role' ? data.role : previousRole}));
  return result;
}

function requireUnreferenced(dao, record) {
  const usersId = record.collection().id;
  const collections = dao.findCollectionsByType('base').concat(dao.findCollectionsByType('auth'));
  for (const collection of collections) {
    const fields = JSON.parse(JSON.stringify(collection.schema));
    for (const field of fields) {
      if (field.type !== 'relation' || field.options.collectionId !== usersId) continue;
      // A normal PocketBase delete can cascade or clear reverse relations. Keep
      // both linked records and their historical attribution intact instead.
      const linked = dao.findRecordsByFilter(collection.id, field.name + '.id ?= {:user}', '', 1, 0, {user: record.id});
      if (linked.length) fail(409, 'user_referenced', 'This account is linked to other records and cannot be removed.');
    }
  }
}

function remove(app, info, id) {
  const data = info.data;
  exact(data, ['expected_updated', 'expected_role', 'confirm_email']);
  let result;
  app.dao().runInTransaction(dao => {
    const actor = authorize(info, dao);
    const record = targetRecord(dao, id);
    baseline(record, data, true);
    if (typeof data.confirm_email !== 'string' || !data.confirm_email || data.confirm_email !== record.getString('email')) {
      fail(400, 'confirmation_required', 'Type the account email address exactly to confirm removal.');
    }
    if (record.id === actor.id) fail(403, 'self_remove_protected', 'You cannot remove your own account.');
    if (record.getString('role') === 'admin') {
      const humans = dao.findRecordsByFilter('users', 'role = "admin"', '', 0, 0).filter(user => !isService(user));
      if (humans.length <= 1) fail(403, 'last_admin_protected', 'At least one human administrator must remain.');
    }
    requireUnreferenced(dao, record);
    dao.deleteRecord(record);
    result = {id: record.id, outcome: 'user_removed'};
  });
  console.log(JSON.stringify({event: 'talent_user_removed', actor_id: info.authRecord.id, target_id: id}));
  return result;
}

exports.handle = function(c, app, action) {
  c.response().header().set('Cache-Control', 'no-store');
  try {
    const info = $apis.requestInfo(c);
    authorize(info, app.dao());
    const result = action === 'list' ? list(c, app, info)
      : action === 'create' ? create(app, info)
        : action === 'remove' ? remove(app, info, c.pathParam('id'))
          : change(app, info, c.pathParam('id'), action);
    return c.json(action === 'create' ? 201 : 200, result);
  } catch (error) {
    const status = Number(error.status) || 500;
    return c.json(status, {error: error.code || 'user_management_failed',
      message: status < 500 ? error.message : 'The user-management request could not be completed.'});
  }
};

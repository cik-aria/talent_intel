/** Named-admin user management. PocketBase 0.22.14; no collection-rule changes. */
routerAdd('GET', '/api/talent/users', c => {
  return require(__hooks + '/talent_users_lib.js').handle(c, $app, 'list');
});
routerAdd('POST', '/api/talent/users', c => {
  return require(__hooks + '/talent_users_lib.js').handle(c, $app, 'create');
});
routerAdd('POST', '/api/talent/users/:id/role', c => {
  return require(__hooks + '/talent_users_lib.js').handle(c, $app, 'role');
});
routerAdd('POST', '/api/talent/users/:id/password', c => {
  return require(__hooks + '/talent_users_lib.js').handle(c, $app, 'password');
});
routerAdd('POST', '/api/talent/users/:id/remove', c => {
  return require(__hooks + '/talent_users_lib.js').handle(c, $app, 'remove');
});

// The historical self-delete rule must not bypass service/last-admin safeguards.
// Maintenance through a PocketBase superuser remains available outside the app.
onRecordBeforeDeleteRequest(e => {
  const info = $apis.requestInfo(e.httpContext);
  if (!info.admin) throw new ForbiddenError('User deletion is not available through the application.');
}, 'users');

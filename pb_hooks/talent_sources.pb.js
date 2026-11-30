/** The list of data sources. PocketBase 0.22.14; the data_sources collection keeps null API rules. */
routerAdd('GET', '/api/talent/sources', c => {
  return require(__hooks + '/talent_sources_lib.js').handle(c, $app, 'list');
});
routerAdd('POST', '/api/talent/sources', c => {
  return require(__hooks + '/talent_sources_lib.js').handle(c, $app, 'add');
});
routerAdd('POST', '/api/talent/sources/import', c => {
  return require(__hooks + '/talent_sources_lib.js').handle(c, $app, 'import');
});
routerAdd('POST', '/api/talent/sources/:id/edit', c => {
  return require(__hooks + '/talent_sources_lib.js').handle(c, $app, 'edit');
});
routerAdd('POST', '/api/talent/sources/:id/disable', c => {
  return require(__hooks + '/talent_sources_lib.js').handle(c, $app, 'disable');
});
routerAdd('POST', '/api/talent/sources/:id/restore', c => {
  return require(__hooks + '/talent_sources_lib.js').handle(c, $app, 'restore');
});

const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../public/workspace.js'), 'utf8');
// index is the public landing page; directory owns the talent workspace.
for (const page of ['directory', 'company', 'relationships', 'pathways', 'succession', 'reports', 'guide',
                    'profile', 'data-status', 'company-profile', 'users']) {
  for (const route of ['/' + page, '/' + page + '.html']) {
    test('workspace initializes on ' + route, () => {
      let classes;
      const stop = new Error('route recognized');
      assert.throws(() => vm.runInNewContext(source, {
        location: {pathname: route},
        document: {body: {classList: {add(...values) {classes = values; throw stop;}}}}
      }), error => error === stop);
      assert.deepEqual(classes, ['workspace', 'workspace-' + page]);
    });
  }
}
for (const route of ['/', '/index', '/index.html', '/login', '/login.html', '/edit.html', '/unknown']) {
  test('standalone route does not initialize workspace: ' + route, () => {
    vm.runInNewContext(source, {location: {pathname: route}, document: {}});
  });
}

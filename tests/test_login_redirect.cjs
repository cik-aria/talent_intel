const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '../public/login.html'), 'utf8');
const source = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].at(-1)[1];

async function redirect(next, loggedIn) {
  let dest;
  const elements = Object.fromEntries(['email', 'password', 'error-msg', 'login-btn', 'google-btn'].map(k => [k, {value: 'test', style: {}}]));
  const context = {URL, URLSearchParams,
    location: {hostname: 'talent.example', origin: 'https://talent.example', href: 'https://talent.example/login.html',
      search: '?next=' + encodeURIComponent(next), replace: value => { dest = value; }},
    localStorage: {getItem: () => loggedIn ? 'token' : null, setItem() {}},
    document: {getElementById: id => elements[id]},
    fetch: async () => ({ok: true, json: async () => ({token: 'token', record: {}})})};
  vm.createContext(context);
  vm.runInContext(source, context);
  if (!loggedIn) await vm.runInContext('doLogin()', context);
  return new URL(dest, context.location.href).href;
}

for (const loggedIn of [true, false]) {
  for (const next of ['javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'data:text/html,test', '//evil.example', 'https://evil.example', '/\\evil.example']) {
    test(`reject ${next}, existing session=${loggedIn}`, async () => {
      assert.equal(await redirect(next, loggedIn), 'https://talent.example/directory.html');
    });
  }
  test(`preserve internal route and query, existing session=${loggedIn}`, async () => {
    assert.equal(await redirect('/profile.html?id=person#roles', loggedIn), 'https://talent.example/profile.html?id=person#roles');
  });
}

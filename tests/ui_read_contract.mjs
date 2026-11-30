// Test the current page read helpers without network requests or a live database.
import assert from 'node:assert/strict';
import test from 'node:test';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../public/auth.js', import.meta.url), 'utf8');
function client({hostname = 'talent.example', token = 'fixture-token', status = 200, body = {}} = {}) {
  const storage = new Map(token ? [['pb_token', token], ['pb_user', JSON.stringify({id: 'user'})]] : []);
  const calls = [];
  const ctx = vm.createContext({
    location: {hostname, replace() {}},
    localStorage: {
      getItem: key => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key)
    },
    document: {addEventListener() {}, getElementById: () => null},
    fetch: async (url, options) => {
      calls.push({url: new URL(url), options});
      return {ok: status >= 200 && status < 300, status, json: async () => body};
    }
  });
  vm.runInContext(source, ctx, {filename: 'auth.js'});
  return {ctx, storage, calls};
}

for (const [hostname, origin] of [['localhost', 'http://127.0.0.1:8095'],
                                ['127.0.0.1', 'http://127.0.0.1:8095'],
                                ['talent.example', 'https://pb.example.com']]) {
  test(`profile lookup uses configured backend for ${hostname}`, async () => {
    const row = {id: 'a'.repeat(15), slug: 'jane_tan'};
    const {ctx, calls} = client({hostname, body: {items: [row]}});
    assert.deepEqual(await ctx.pbFindBySlug('jane_tan'), row);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url.origin, origin);
    assert.equal(calls[0].url.pathname, '/api/collections/people/records');
    assert.equal(calls[0].url.searchParams.get('filter'), 'slug="jane_tan"');
    assert.equal(calls[0].url.searchParams.get('perPage'), '1');
    assert.equal(calls[0].options.headers.Authorization, 'Bearer fixture-token');
  });
}

test('profile lookup by record ID supports report links', async () => {
  const row = {id: 'a'.repeat(15), full_name: 'Jane Tan'};
  const {ctx, calls} = client({body: row});
  assert.deepEqual(await ctx.pbFindById(row.id), row);
  assert.equal(calls[0].url.pathname, '/api/collections/people/records/' + row.id);
  assert.equal(calls[0].options.headers.Authorization, 'Bearer fixture-token');
});

test('invalid record IDs never make a request', async () => {
  const {ctx, calls} = client();
  for (const id of ['', '../users', 'jane_tan', 'A'.repeat(15), 'a'.repeat(16)]) {
    assert.equal(await ctx.pbFindById(id), null);
  }
  assert.equal(calls.length, 0);
});

test('absent profiles return null', async () => {
  assert.equal(await client({body: {items: []}}).ctx.pbFindBySlug('absent'), null);
  assert.equal(await client({status: 404}).ctx.pbFindById('a'.repeat(15)), null);
});

for (const key of ['relationships', 'relationships_ego_001', 'succession', 'pathways', 'company_news']) {
  test(`private dataset ${key} uses site_datasets and the current token`, async () => {
    const payload = {people: [{id: 'fixture'}]};
    const {ctx, calls, storage} = client({body: {items: [{payload}]}});
    storage.set('pb_token', 'new-token');
    assert.deepEqual(await ctx.pbFetchDataset(key), payload);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url.pathname, '/api/collections/site_datasets/records');
    assert.equal(calls[0].url.searchParams.get('filter'), `key="${key}"`);
    assert.equal(calls[0].options.headers.Authorization, 'Bearer new-token');
  });
}

for (const status of [401, 403]) {
  test(`dataset HTTP ${status} clears the session and returns no private data`, async () => {
    const {ctx, storage} = client({status});
    assert.equal(await ctx.pbFetchDataset('succession'), null);
    assert.equal(storage.has('pb_token'), false);
    assert.equal(storage.has('pb_user'), false);
  });
}

test('missing dataset returns null', async () => {
  assert.equal(await client({body: {items: []}}).ctx.pbFetchDataset('succession'), null);
});

test('server error is surfaced without discarding a valid session', async () => {
  const {ctx, storage} = client({status: 503});
  await assert.rejects(ctx.pbFetchDataset('succession'), /HTTP 503/);
  assert.equal(storage.get('pb_token'), 'fixture-token');
});

test('network failure is surfaced without a stale data fallback', async () => {
  const {ctx} = client();
  ctx.fetch = async () => { throw new Error('offline'); };
  await assert.rejects(ctx.pbFetchDataset('succession'), /offline/);
});

test('successful login stores the returned named-user session', async () => {
  const user = {id: 'user', email: 'fixture@example.org'};
  const {ctx, storage, calls} = client({token: null, body: {token: 'new-token', record: user}});
  assert.deepEqual(await ctx.pbLogin(user.email, 'fixture-password'), user);
  assert.equal(calls[0].url.pathname, '/api/collections/users/auth-with-password');
  assert.equal(calls[0].options.method, 'POST');
  assert.deepEqual(JSON.parse(calls[0].options.body), {identity: user.email, password: 'fixture-password'});
  assert.equal(storage.get('pb_token'), 'new-token');
  assert.deepEqual(JSON.parse(storage.get('pb_user')), user);
});

test('failed login does not create a session', async () => {
  const {ctx, storage} = client({token: null, status: 400, body: {message: 'Invalid credentials'}});
  await assert.rejects(ctx.pbLogin('fixture@example.org', 'wrong'), /Invalid credentials/);
  assert.equal(storage.size, 0);
});

test('logout clears stored auth and corrupt user metadata is tolerated', async () => {
  const {ctx, storage} = client();
  storage.set('pb_user', '{invalid');
  assert.equal(ctx.pbGetUser(), null);
  await ctx.pbLogout();
  assert.equal(ctx.pbIsLoggedIn(), false);
  assert.equal(ctx.pbGetUser(), null);
});

// User management journeys use synthetic accounts and never touch production.
const {chromium} = require(process.env.S12_PLAYWRIGHT);
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const config = JSON.parse(process.env.S12_BROWSER_FIXTURE);

(async () => {
  const browser = await chromium.launch({headless: true, executablePath: process.env.S12_CHROMIUM});
  try {
    const context = await browser.newContext({viewport: {width: 1440, height: 1000}, reducedMotion: 'reduce'});
    const actor = {id: 'admin0000000001', name: 'Fixture Admin', email: 'admin@example.org', role: 'admin'};
    const users = Array.from({length: 13}, (_, i) => ({
      id: String(i).padStart(15, 'u'), name: `Synthetic User ${i}`, email: `user${i}@example.org`,
      username: `user${i}`, role: i < 2 ? 'admin' : 'user', verified: i === 1,
      created: '2026-01-01 00:00:00.000Z', updated: '2026-10-01 00:00:00.000Z',
      is_self: i === 0, is_service: i === 1
    }));
    Object.assign(users[0], actor, {is_self: true});
    users[2].name = 'Jane <img src=x onerror="window.testXss=1">';
    const page = await context.newPage();
    await page.clock.install();
    page.setDefaultTimeout(10000);
    const errors = [], writes = [];
    page.on('pageerror', error => errors.push(error.message));
    await context.addInitScript(({actor}) => {
      if (sessionStorage.getItem('users_test_initialized')) return;
      sessionStorage.setItem('users_test_initialized', '1');
      localStorage.setItem('pb_token', 'fixture-token');
      localStorage.setItem('pb_user', JSON.stringify(actor));
    }, {actor});
    let denyReads = 0, conflictRole = false, denyWrite = false, protectedWrite = false;
    let removeError = null, removeAbort = false, removeUnconfirmed = false, holdRemove = false;
    let releaseRemove, markRemoveHeld;
    let releaseRead, readHeld;
    let holdRead = false;
    let markReadHeld;
    await context.route('**/*', async route => {
      const req = route.request(), url = new URL(req.url());
      if (url.origin === config.url) return route.continue();
      if (url.origin !== 'http://127.0.0.1:8095') return route.abort();
      const reply = (body, status = 200) => route.fulfill({status, json: body,
        headers: {'Access-Control-Allow-Origin': config.url,
                  'Access-Control-Allow-Headers': 'authorization,content-type'}});
      if (req.method() === 'OPTIONS') return reply({});
      assert.equal(req.headers().authorization, 'Bearer fixture-token');
      if (url.pathname === '/api/collections/people/records') return reply({items: [], totalItems: 0});
      assert.ok(url.pathname.startsWith('/api/talent/users'), 'Only user-management API expected');
      if (req.method() === 'GET') {
        if (holdRead) {
          const captured = JSON.parse(JSON.stringify(users));
          await new Promise(resolve => { releaseRead = resolve; markReadHeld(); });
          return reply({page: 1, perPage: 10, totalItems: captured.length, totalPages: 2, items: captured.slice(0, 10)});
        }
        if (denyReads) return reply({error: denyReads === 401 ? 'unauthenticated' : 'forbidden', message: 'Administrator access is required.'}, denyReads);
        assert.equal(url.searchParams.get('perPage'), '10');
        const number = Number(url.searchParams.get('page'));
        return reply({page: number, perPage: 10, totalItems: users.length,
          totalPages: Math.ceil(users.length / 10), items: users.slice((number - 1) * 10, number * 10)});
      }
      const body = req.postDataJSON();
      writes.push({path: url.pathname, body});
      if (denyWrite) return reply({error: 'forbidden', message: 'Administrator access is required.'}, 403);
      if (protectedWrite) return reply({error: 'last_admin_protected', message: 'At least one human administrator must remain.'}, 403);
      if (url.pathname === '/api/talent/users') {
        assert.deepEqual(Object.keys(body).sort(), ['email', 'name', 'password', 'passwordConfirm', 'role']);
        assert.equal(body.role, 'user');
        const item = {...users[3], id: 'created00000001', name: body.name, email: body.email, role: body.role};
        users.push(item);
        return reply({item}, 201);
      }
      const target = users.find(u => url.pathname.includes('/' + u.id + '/'));
      assert.ok(target, 'Mutation needs an existing target');
      assert.equal(body.expected_updated, target.updated);
      if (url.pathname.endsWith('/remove')) {
        assert.deepEqual(Object.keys(body).sort(), ['confirm_email', 'expected_role', 'expected_updated']);
        assert.equal(body.expected_role, target.role);
        assert.equal(body.confirm_email, target.email);
        if (removeAbort) return route.abort();
        if (holdRemove) {
          await new Promise(resolve => { releaseRemove = resolve; markRemoveHeld(); });
          return reply({id: target.id, outcome: 'user_removed'});
        }
        if (removeError) {
          if (removeError.status === 404 && removeError.error === 'user_not_found') users.splice(users.indexOf(target), 1);
          return reply({error: removeError.error, message: removeError.message}, removeError.status);
        }
        if (removeUnconfirmed) return reply({id: target.id, outcome: 'unconfirmed'});
        users.splice(users.indexOf(target), 1);
        return reply({id: target.id, outcome: 'user_removed'});
      }
      if (url.pathname.endsWith('/role')) {
        assert.equal(body.expected_role, target.role);
        if (conflictRole) return reply({error: 'account_conflict', message: 'This account changed. Refresh users before trying again.'}, 409);
        assert.deepEqual(Object.keys(body).sort(), ['expected_role', 'expected_updated', 'role']);
        target.role = body.role;
        target.updated = '2026-10-31 00:01:00.000Z';
        return reply({item: target});
      }
      assert.ok(url.pathname.endsWith('/password'));
      assert.deepEqual(Object.keys(body).sort(), ['expected_updated', 'password', 'passwordConfirm']);
      assert.equal(body.password, body.passwordConfirm);
      target.updated = '2026-10-31 00:02:00.000Z';
      return reply({id: target.id, outcome: 'password_updated', is_self: target.is_self});
    });

    const rows = () => page.locator('#users-body tr[data-user-id]');
    const userRow = id => page.locator(`#users-body tr[data-user-id="${id}"]`);
    const screenshot = async name => {
      if (!process.env.S12_UI_SCREENSHOTS) return;
      fs.mkdirSync(process.env.S12_UI_SCREENSHOTS, {recursive: true});
      await page.screenshot({path: path.join(process.env.S12_UI_SCREENSHOTS, name + '.png')});
    };
    const open = async () => {
      await page.goto(config.url + '/users.html');
      await page.locator('#users-content').waitFor({state: 'visible'});
    };
    await open();
    assert.equal(await rows().count(), 10);
    assert.equal(await page.locator('#user-management-link').getAttribute('href'), 'users.html');
    assert.equal(await page.locator('#users-count').innerText(), '13 users');
    assert.equal(await page.locator('#users-body img').count(), 0);
    assert.equal(await page.evaluate(() => window.testXss), undefined);
    assert.equal(await userRow(actor.id).getByRole('button', {name: 'Edit role'}).isDisabled(), true);
    assert.equal(await userRow(users[1].id).getByRole('button', {name: 'Edit role'}).isDisabled(), true);
    assert.equal(await userRow(users[1].id).getByRole('button', {name: 'Set password'}).isDisabled(), true);
    assert.equal(await userRow(actor.id).getByRole('button', {name: 'Remove', exact: true}).isDisabled(), true);
    assert.equal(await userRow(users[1].id).getByRole('button', {name: 'Remove', exact: true}).isDisabled(), true);
    await screenshot('users-desktop');
    await page.locator('#users-next').click();
    await page.waitForFunction(() => document.querySelectorAll('#users-body tr[data-user-id]').length === 3);
    assert.equal(await rows().count(), 3);
    assert.match(await page.locator('#users-range').innerText(), /11\s*[–-]\s*13\s+of\s+13/);
    await page.locator('#users-prev').click();
    await page.waitForFunction(() => document.querySelectorAll('#users-body tr[data-user-id]').length === 10);

    await page.locator('#user-add').click();
    assert.equal(await page.locator('#user-role').inputValue(), 'user');
    await screenshot('users-add-dialog');
    await page.locator('#user-name').fill('admin');
    await page.clock.runFor(6000);
    assert.equal(await page.locator('#user-name').inputValue(), 'admin', 'Filter autofill cleanup must not erase account names');
    await page.locator('#user-name').fill('New Synthetic Person');
    await page.locator('#user-email').fill('new@example.org');
    await page.locator('#user-password').fill('SyntheticPassword123!');
    await page.locator('#user-password-confirm').fill('SyntheticPassword123!');
    await page.locator('#user-save').click();
    await page.locator('#user-dialog').waitFor({state: 'hidden'});
    await page.waitForFunction(() => document.querySelector('#users-count').textContent === '14 users');
    assert.equal(await page.locator('#user-password').inputValue(), '');
    assert.equal(await page.locator('#user-password-confirm').inputValue(), '');
    assert.equal(await page.evaluate(() => Object.values(localStorage).some(value => value.includes('SyntheticPassword123!'))), false);

    await userRow(users[2].id).getByRole('button', {name: 'Edit role'}).click();
    await page.locator('#user-role').selectOption('admin');
    await page.locator('#user-save').click();
    await page.locator('#user-dialog').waitFor({state: 'hidden'});
    await page.waitForFunction(id => document.querySelector(`[data-user-id="${id}"] [data-role]`).textContent === 'Admin', users[2].id);
    await page.waitForFunction(() => /role updated.*sign out and sign in again/i.test(document.querySelector('#users-notice').textContent));
    await userRow(users[2].id).getByRole('button', {name: 'Set password'}).click();
    const beforeLongPassword = writes.length;
    await page.locator('#user-password').fill('😀'.repeat(20));
    await page.locator('#user-password-confirm').fill('😀'.repeat(20));
    await page.locator('#user-save').click();
    assert.match(await page.locator('#dialog-error').innerText(), /shorter|72/i);
    assert.equal(writes.length, beforeLongPassword, 'Oversized UTF-8 passwords never leave the browser');
    assert.equal(await page.locator('#user-password').inputValue(), '');
    await page.locator('#user-password').fill('FreshSyntheticPassword123!');
    await page.locator('#user-password-confirm').fill('FreshSyntheticPassword123!');
    await page.locator('#user-save').click();
    await page.locator('#user-dialog').waitFor({state: 'hidden'});
    assert.equal(await page.locator('#user-password').inputValue(), '');
    await page.waitForFunction(() => /password.*(updated|set)/i.test(document.querySelector('#users-notice').textContent));
    assert.match(await page.locator('#users-notice').innerText(), /password.*(updated|set)/i);

    protectedWrite = true;
    await userRow(users[2].id).getByRole('button', {name: 'Edit role'}).click();
    await page.locator('#user-role').selectOption('user');
    await page.locator('#user-save').click();
    await page.waitForFunction(() => /administrator must remain/i.test(document.querySelector('#dialog-error').textContent));
    assert.equal(await rows().count(), 10, 'A protected-action denial does not falsely remove administrator access');
    await page.locator('#user-cancel').click();
    assert.equal(await page.locator('#user-target').textContent(), '', 'Closed dialogs release private account identity');
    protectedWrite = false;

    conflictRole = true;
    await userRow(users[3].id).getByRole('button', {name: 'Edit role'}).click();
    await page.locator('#user-role').selectOption('admin');
    await page.locator('#user-save').click();
    await page.locator('#user-dialog').waitFor({state: 'hidden'});
    assert.match(await page.locator('#users-notice').innerText(), /refresh/i);
    assert.equal(await rows().count(), 0, 'A conflict requires a fresh baseline');
    conflictRole = false;
    await page.locator('#users-refresh').click();
    await page.locator('#users-content').waitFor({state: 'visible'});
    await page.locator('#user-add').click();
    await page.locator('#user-password').fill('NeverKeepThisPassword123!');
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('#user-password').inputValue(), '', 'Closing a dialog clears passwords');
    await page.setViewportSize({width: 390, height: 844});
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'Mobile page must not overflow');
    await screenshot('users-mobile');

    await page.setViewportSize({width: 1440, height: 1000});
    const removeTarget = {...users[2]};
    const openRemove = async target => {
      await userRow(target.id).getByRole('button', {name: 'Remove', exact: true}).click();
      assert.equal(await page.locator('#user-dialog-title').innerText(), 'Remove user');
      assert.equal(await page.locator('#user-remove-email').isVisible(), true);
      assert.equal(await page.locator('#user-password').isDisabled(), true);
      assert.equal(await page.locator('#user-role').isDisabled(), true);
      assert.equal(await page.locator('#user-target img').count(), 0);
    };
    const submitRemove = async target => {
      await page.locator('#user-remove-email').fill(target.email);
      await page.locator('#user-save').click();
    };
    await openRemove(removeTarget);
    await screenshot('users-remove-dialog');
    const beforeCancel = writes.length;
    await page.locator('#user-remove-email').fill('wrong@example.org');
    await page.locator('#user-save').click();
    assert.match(await page.locator('#dialog-error').innerText(), /email.*match|type.*email/i);
    assert.equal(writes.length, beforeCancel, 'Wrong confirmation never submits a removal');
    await page.locator('#user-remove-email').fill(removeTarget.email);
    await page.clock.runFor(6000);
    assert.equal(await page.locator('#user-remove-email').inputValue(), removeTarget.email, 'Autofill cleanup preserves typed removal confirmation');
    await page.locator('#user-cancel').click();
    assert.equal(writes.length, beforeCancel, 'Cancel never submits a removal');
    assert.equal(await page.locator('#user-remove-email').inputValue(), '');
    assert.equal(await page.locator('#user-target').textContent(), '');

    for (const error of [
      {status: 400, error: 'email_confirmation_mismatch', message: 'Email confirmation does not match.'},
      {status: 403, error: 'self_remove_protected', message: 'You cannot remove your own account.'},
      {status: 403, error: 'last_admin_protected', message: 'At least one human administrator must remain.'},
      {status: 409, error: 'user_referenced', message: 'This account is referenced by other records and cannot be removed.'}
    ]) {
      removeError = error;
      await openRemove(removeTarget); await submitRemove(removeTarget);
      await page.waitForFunction(message => document.querySelector('#dialog-error').textContent === message, error.message);
      assert.equal(await rows().count(), 10, 'A protected removal leaves administrator access and the list intact');
      await page.locator('#user-cancel').click();
    }
    removeError = {status: 409, error: 'user_changed', message: 'This account changed. Refresh the user list before trying again.'};
    await openRemove(removeTarget); await submitRemove(removeTarget);
    await page.locator('#user-dialog').waitFor({state: 'hidden'});
    assert.equal(await rows().count(), 0, 'Stale removal needs a fresh baseline');
    assert.match(await page.locator('#users-notice').innerText(), /refresh/i);
    removeError = null;
    await page.locator('#users-refresh').click(); await page.locator('#users-content').waitFor({state: 'visible'});

    removeError = {status: 404, error: 'user_not_found', message: 'The user account was not found.'};
    const absentTarget = {...users[3]};
    await openRemove(absentTarget); await submitRemove(absentTarget);
    await page.locator('#user-dialog').waitFor({state: 'hidden'});
    await page.waitForFunction(() => /no longer exists|already removed/i.test(document.querySelector('#users-notice').textContent));
    assert.equal(await userRow(absentTarget.id).count(), 0);
    assert.doesNotMatch(await page.locator('#users-notice').innerText(), /^User removed/);
    removeError = null;

    for (const uncertain of ['receipt', 'network', 'missing-route']) {
      removeUnconfirmed = uncertain === 'receipt'; removeAbort = uncertain === 'network';
      removeError = uncertain === 'missing-route' ? {status: 404, error: 'not_found', message: 'API route unavailable.'} : null;
      await openRemove(removeTarget); await submitRemove(removeTarget);
      await page.locator('#user-dialog').waitFor({state: 'hidden'});
      assert.match(await page.locator('#users-notice').innerText(), /could not confirm.*refresh/i);
      assert.equal(await rows().count(), 0);
      removeUnconfirmed = false; removeAbort = false; removeError = null;
      await page.locator('#users-refresh').click(); await page.locator('#users-content').waitFor({state: 'visible'});
    }

    await page.locator('#users-next').click();
    await page.waitForFunction(() => document.querySelector('#users-range').textContent.startsWith('11'));
    const finalPage = users.slice(10).map(user => ({...user}));
    assert.ok(finalPage.length > 0);
    for (const account of finalPage) {
      await openRemove(account); await submitRemove(account);
      await page.locator('#user-dialog').waitFor({state: 'hidden'});
      await page.waitForFunction(() => /^User removed\./.test(document.querySelector('#users-notice').textContent));
      assert.equal(await userRow(account.id).count(), 0);
    }
    assert.equal(users.length, 10);
    assert.equal(await rows().count(), 10, 'Removing the final second-page row returns to the preceding page');
    assert.match(await page.locator('#users-range').innerText(), /1\s*[–-]\s*10\s+of\s+10/);
    assert.equal(await page.locator('#users-prev').isDisabled(), true);
    assert.equal(await page.locator('#users-next').isDisabled(), true);

    denyWrite = true;
    await userRow(users[3].id).getByRole('button', {name: 'Set password'}).click();
    await page.locator('#user-password').fill('DeniedSyntheticPassword123!');
    await page.locator('#user-password-confirm').fill('DeniedSyntheticPassword123!');
    await page.locator('#user-save').click();
    await page.waitForFunction(() => document.querySelector('#users-body').children.length === 0);
    assert.equal(await page.locator('#user-password').inputValue(), '');
    assert.equal(await page.locator('#user-add').isDisabled(), true);
    denyWrite = false;

    denyReads = 403;
    await page.reload();
    await page.waitForFunction(() => /administrator/i.test(document.querySelector('#users-notice').textContent));
    assert.equal(await rows().count(), 0);
    denyReads = 0;
    await page.locator('#users-refresh').click();
    await page.locator('#users-content').waitFor({state: 'visible'});
    await openRemove(removeTarget);
    holdRemove = true;
    const removalHeld = new Promise(resolve => { markRemoveHeld = resolve; });
    await submitRemove(removeTarget); await removalHeld;
    await page.evaluate(() => pbClearAuth());
    releaseRemove(); holdRemove = false;
    await page.waitForTimeout(100);
    assert.equal(await rows().count(), 0, 'Late removal receipts cannot repopulate a logged-out list');
    assert.equal(await page.locator('#user-remove-email').inputValue(), '', 'Logout clears typed account confirmation');
    assert.equal(await page.locator('#user-target').textContent(), '');
    await page.evaluate(actor => {localStorage.setItem('pb_token', 'fixture-token'); localStorage.setItem('pb_user', JSON.stringify(actor));}, actor);
    await open();
    holdRead = true;
    readHeld = new Promise(resolve => { markReadHeld = resolve; });
    await page.locator('#users-refresh').click();
    await readHeld;
    await page.evaluate(() => pbClearAuth());
    releaseRead();
    holdRead = false;
    await page.waitForTimeout(100);
    assert.equal(await rows().count(), 0, 'Late reads cannot restore a logged-out account list');
    assert.equal(await page.locator('#user-password').inputValue(), '');

    await page.evaluate(actor => {localStorage.setItem('pb_token', 'fixture-token'); localStorage.setItem('pb_user', JSON.stringify(actor));}, actor);
    denyReads = 401;
    await page.goto(config.url + '/users.html');
    await page.waitForURL('**/login.html?next=*');
    await page.waitForLoadState('domcontentloaded');
    assert.equal(await page.evaluate(() => localStorage.getItem('pb_token')), null);
    denyReads = 0;
    await page.evaluate(actor => {localStorage.setItem('pb_token', 'fixture-token'); localStorage.setItem('pb_user', JSON.stringify(actor));}, actor);
    await open();
    await userRow(actor.id).getByRole('button', {name: 'Set password'}).click();
    await page.locator('#user-password').fill('OwnSyntheticPassword123!');
    await page.locator('#user-password-confirm').fill('OwnSyntheticPassword123!');
    await page.locator('#user-save').click();
    await page.waitForURL('**/login.html');
    await page.waitForLoadState('domcontentloaded');
    assert.equal(await page.evaluate(() => localStorage.getItem('pb_token')), null);
    await page.evaluate(actor => {localStorage.setItem('pb_token', 'fixture-token'); localStorage.setItem('pb_user', JSON.stringify({...actor, role: 'user'}));}, actor);
    await page.goto(config.url + '/users.html');
    await page.waitForFunction(() => /administrator/i.test(document.querySelector('#users-notice').textContent));
    assert.equal(await page.locator('#user-management-link').count(), 0);
    assert.equal(await rows().count(), 0);
    assert.ok(writes.length >= 5);
    assert.deepEqual(errors, []);
    console.log('User management browser journeys passed');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });

// Exercise the current static pages. Backend contracts have separate real-PB tests.
const {chromium} = require(process.env.S12_PLAYWRIGHT);
const assert = require('node:assert/strict');
const config = JSON.parse(process.env.S12_BROWSER_FIXTURE);

(async () => {
  const browser = await chromium.launch({headless: true, executablePath: process.env.S12_CHROMIUM});
  try {
    const context = await browser.newContext({viewport: {width: 1440, height: 1000}});
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const errors = [], reads = [];
    page.on('pageerror', e => errors.push(e.message));
    const people = Array.from({length: 13}, (_, i) => ({
      id: String(i).padStart(15, 'a'), slug: 'fixture_' + i,
      full_name: i ? `Synthetic Person ${i}` : 'Jane Tan <img src=x onerror="window.testXss=1">',
      current_primary_role: 'Director', current_primary_org: 'Synthetic Company',
      career_stage: 'Executive', roles: [{org_id: 'ORG1', organization: 'Synthetic Company',
        role_title: 'Director', is_current: true, status: 'active', role_category: 'board'}],
      updated: '2026-09-29 00:00:00.000Z', last_updated: '2026-09-29',
      industry_experience: '', data_quality: 'High'
    }));
    Object.assign(people[0], {date_of_birth: '1973-06-25', estimated_age: 50,
      date_of_birth_evidence: {fact: {source_url: 'https://www.mof.gov.my/official-biography'}},
      updated: '2026-10-31 00:18:26.000Z'});
    await page.clock.setFixedTime(new Date('2026-10-31T00:00:00Z'));
    const user = {id: 'fixture-user', email: 'fixture@example.org', name: 'Fixture'};
    let denyReads = false;
    let delayedPage, releasePeople, markPeopleHeld;
    const peopleHeld = new Promise(resolve => { markPeopleHeld = resolve; });
    let releaseSignature;
    let markSignatureHeld;
    const signatureHeld = new Promise(resolve => { markSignatureHeld = resolve; });
    await context.route('**/*', async route => {
      const req = route.request(), url = new URL(req.url());
      if (url.origin === config.url) return route.continue();
      // Offline behavioral test, not visual QA: preserve Tailwind's visibility
      // utility so hidden dialogs do not cover the page when the CDN is blocked.
      if (url.hostname === 'cdn.tailwindcss.com') return route.fulfill({
        contentType: 'text/javascript', body: `document.addEventListener('DOMContentLoaded',()=>{
          const style=document.createElement('style');
          style.textContent='.hidden{display:none}';document.head.append(style);});`
      });
      if (url.origin !== 'http://127.0.0.1:8095') return route.abort();
      const reply = (body, status = 200) => route.fulfill({status, json: body,
        headers: {'Access-Control-Allow-Origin': config.url,
                  'Access-Control-Allow-Headers': 'authorization,content-type'}});
      if (req.method() === 'OPTIONS') return reply({});
      if (url.pathname.endsWith('/auth-with-password')) {
        assert.deepEqual(req.postDataJSON(), {identity: user.email, password: 'fixture-password'});
        return reply({token: 'fixture-token', record: user});
      }
      assert.equal(req.headers().authorization, 'Bearer fixture-token');
      assert.equal(req.method(), 'GET');
      reads.push(url.pathname);
      if (denyReads) {
        if (url.pathname === '/api/collections/people/records' && url.searchParams.get('fields') === 'updated') {
          await new Promise(resolve => { releaseSignature = resolve; markSignatureHeld(); });
        }
        return reply({message: 'Expired'}, 401);
      }
      let items;
      if (url.pathname === '/api/collections/people/records') {
        const filter = url.searchParams.get('filter');
        items = filter ? people.filter(p => filter === `slug="${p.slug}"`) : people;
        if (url.searchParams.get('perPage') === '1') items = items.slice(0, 1);
        const fields = url.searchParams.get('fields');
        if (fields?.startsWith('slug,')) {
          assert.ok(fields.split(',').includes('date_of_birth'), 'Directory must request verified DOB');
          items = items.map(p => Object.fromEntries(fields.split(',').filter(k => k in p).map(k => [k, p[k]])));
        }
      } else if (url.pathname.startsWith('/api/collections/people/records/')) {
        const p = people.find(p => url.pathname.endsWith('/' + p.id));
        return p ? reply(p) : reply({}, 404);
      } else if (url.pathname === '/api/collections/organisations/records') {
        items = [{id: 'orgfixture', org_id: 'ORG1', name: 'Synthetic Company'}];
      } else if (url.pathname === '/api/collections/person_history/records') {
        items = [];
      } else {
        throw new Error('Unexpected API request: ' + url.pathname);
      }
      if (delayedPage && req.frame().page() === delayedPage && url.searchParams.get('fields')?.startsWith('slug,')) {
        await new Promise(resolve => { releasePeople = resolve; markPeopleHeld(); });
      }
      return reply({items, totalItems: url.searchParams.has('filter') ? items.length : people.length,
                    totalPages: 1, page: 1});
    });

    await page.goto(config.url + '/index.html');
    assert.equal(await page.locator('#workspace-nav').count(), 0);
    await page.goto(config.url + '/directory.html');
    await page.waitForURL('**/login.html?next=*');
    await page.goto(config.url + '/login.html?next=' + encodeURIComponent('javascript:window.testXss=1'));
    await page.locator('#email').fill(user.email);
    await page.locator('#password').fill('fixture-password');
    await page.locator('#login-btn').click();
    await page.waitForURL(config.url + '/directory.html');
    await page.waitForFunction(() => document.querySelector('#table-body').children.length > 0);
    await page.locator('#per-page').selectOption('10');
    assert.equal(await page.locator('#table-body tr').count(), 10);
    await page.locator('#pagination button').filter({hasText: /^2$/}).click();
    assert.equal(await page.locator('#table-body tr').count(), 3);
    await page.locator('#filter-name').click(); // focus releases the autofill guard
    await page.locator('#filter-name').fill('NOT_PRESENT');
    await page.waitForFunction(() => document.querySelector('#table-body').children.length === 0);
    await page.locator('#filter-name').fill('Jane');
    await page.waitForFunction(() => document.querySelector('#table-body').children.length === 1);
    assert.equal(await page.locator('#sc-avgage').textContent(), '53.0');
    assert.equal(await page.locator('#last-updated').textContent(), 'Updated 31/10/2026');
    assert.equal(await page.locator('#table-body img').count(), 0);
    assert.equal(await page.evaluate(() => window.testXss), undefined);

    for (const id of [people[0].slug, people[0].id]) {
      await page.goto(config.url + '/profile.html?id=' + id);
      await page.waitForFunction(() => document.querySelector('#full-name').textContent.includes('Jane Tan'));
      assert.equal(await page.locator('#full-name img').count(), 0);
      assert.equal(await page.evaluate(() => window.testXss), undefined);
      assert.match(await page.locator('#hero-facts').innerText(), /Date of birth: 25 June 1973/);
      assert.equal(await page.locator('#birth-source').getAttribute('href'), 'https://www.mof.gov.my/official-biography');
      assert.match(await page.locator('#hero-facts').innerText(), /53/);
      assert.doesNotMatch(await page.locator('#hero-facts').innerText(), /~50/);
      assert.match(await page.locator('#nav-updated').innerText(), /2026-10-31/);
    }
    people[0].date_of_birth = '';
    await page.reload();
    await page.waitForFunction(() => document.querySelector('#content').style.display === 'block');
    assert.doesNotMatch(await page.locator('#hero-facts').innerText(), /Date of birth:/);
    assert.match(await page.locator('#hero-facts').innerText(), /~50/);
    assert.equal(await page.locator('#birth-source').count(), 0);
    people[0].date_of_birth = '1973-06-25';
    people[0].date_of_birth_evidence.fact.source_url = 'javascript:window.testXss=1';
    await page.reload();
    await page.waitForFunction(() => document.querySelector('#content').style.display === 'block');
    assert.equal(await page.locator('#birth-source').count(), 0);
    assert.equal(await page.evaluate(() => window.testXss), undefined);
    await page.goto(config.url + '/data-status.html');
    await page.waitForFunction(() => document.querySelector('#heat .rl')?.textContent === 'Date of birth');
    assert.match(await page.locator('#heat .cell').first().getAttribute('title'), /1 of 13/);
    await page.goto(config.url + '/edit.html?id=' + people[0].id);
    assert.match(await page.locator('h1').innerText(), /Editing is switched off/);
    assert.equal(await page.locator('form').count(), 0);

    await page.goto(config.url + '/directory.html');
    await page.waitForFunction(() => document.querySelector('#table-body').children.length > 0);
    await page.setViewportSize({width: 390, height: 844});
    await page.locator('.workspace-menu').click();
    assert.equal(await page.locator('.workspace-menu').getAttribute('aria-expanded'), 'true');
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('.workspace-menu').getAttribute('aria-expanded'), 'false');

    // Cache identity includes both backend and account; old account rows cannot be reused.
    await page.waitForFunction(async () => (await cacheRead())?.people?.length === 13);
    // A DOB-only write changes updated, not last_updated or the record count.
    people[0].date_of_birth = '1972-06-25';
    people[0].updated = '2026-10-31 00:25:00.000Z';
    await page.reload();
    await page.waitForFunction(() => allPeople.some(p => p.date_of_birth === '1972-06-25'));
    assert.equal(await page.evaluate(() => talentAge(allPeople.find(p => p.slug === 'fixture_0'))), 54);
    await page.waitForFunction(async () => (await cacheRead())?.people?.[0]?.date_of_birth === '1972-06-25');
    assert.equal(await page.evaluate(async () => {
      const original = localStorage.getItem('pb_user');
      const key = directoryCacheKey();
      localStorage.setItem('pb_user', JSON.stringify({id: 'other-account'}));
      const otherKey = directoryCacheKey(), cached = await cacheRead();
      localStorage.setItem('pb_user', original);
      return key.includes(PB_URL) && key !== otherKey && !cached;
    }), true);

    // Logout must invalidate other tabs and any response still in flight.
    await page.evaluate(() => cacheDrop());
    delayedPage = await context.newPage();
    await delayedPage.goto(config.url + '/directory.html', {waitUntil: 'domcontentloaded'});
    await peopleHeld;
    await page.evaluate(() => pbLogout());
    releasePeople();
    await page.waitForURL('**/login.html');
    await delayedPage.waitForURL('**/login.html');
    assert.equal(await page.evaluate(() => new Promise(resolve => {
      const req = indexedDB.open('talent_directory', 1);
      req.onsuccess = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains('snapshot')) { db.close(); resolve(0); return; }
        const tx = db.transaction('snapshot'), count = tx.objectStore('snapshot').count();
        tx.oncomplete = () => { db.close(); resolve(count.result); };
      };
    })), 0);
    await delayedPage.close(); delayedPage = null;
    await page.locator('#email').fill(user.email);
    await page.locator('#password').fill('fixture-password');
    await page.locator('#login-btn').click();
    await page.waitForURL(config.url + '/directory.html');
    await page.waitForFunction(() => document.querySelector('#table-body').children.length > 0);

    // A cached directory must still check authorization before displaying rows.
    await page.waitForFunction(async () => (await cacheRead())?.people?.length === 13);
    denyReads = true;
    await page.reload({waitUntil: 'domcontentloaded'});
    await signatureHeld;
    assert.ok(releaseSignature, 'authorization probe must be pending');
    assert.equal(await page.locator('#table-body tr').count(), 0);
    releaseSignature();
    await page.waitForURL('**/login.html?next=*');
    assert.equal(await page.evaluate(() => localStorage.getItem('pb_token')), null);
    assert.ok(reads.includes('/api/collections/people/records'));
    assert.deepEqual(errors, []);
    console.log('Current UI browser journeys passed');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });

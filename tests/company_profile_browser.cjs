// Company-profile list behavior against synthetic, read-only PocketBase responses.
const {chromium} = require(process.env.S12_PLAYWRIGHT);
const assert = require('node:assert/strict');
const config = JSON.parse(process.env.S12_BROWSER_FIXTURE);

const primaryOrg = 'ORG00500';
const managementOrg = 'ORG00501';
const emptyOrg = 'ORG00502';
const role = (org, title, category, extra = {}) => ({
  org_id: org, organization: 'Synthetic Company', role_title: title,
  role_category: category, is_current: true, year_from: '2024', ...extra
});
const person = (slug, name, roles) => ({
  id: slug.padEnd(15, '0'), slug, full_name: name, roles,
  gender: 'female', estimated_age: 55, career_stage: 'Pinnacle'
});
const board = Array.from({length: 10}, (_, i) => person(
  `board-${i}`, `Board Member ${String(i).padStart(2, '0')}`,
  [role(primaryOrg, 'Independent Non-Executive Director', 'board')]
));
const chair = person('chair /?&"#', 'Zara <img src=x onerror="window.testXss=1">', [
  role(primaryOrg, 'Chairman', 'board'), role(primaryOrg, 'Executive Adviser', 'executive')
]);
const boardCeo = person('board-ceo', 'Zed Executive', [role(primaryOrg, 'Chief Executive Officer', 'board')]);
const management = [
  person('mgmt-finance', 'Alice Finance', [role(primaryOrg, 'Chief Financial Officer', 'executive')]),
  person('mgmt-ceo', 'Zoe Chief', [role(primaryOrg, 'Chief Executive Officer', 'executive')]),
  person('mgmt-operations', 'Ben Operations', [role(primaryOrg, 'Chief Operating Officer', 'executive')])
];
const managementOnly = person('management-only', 'Management Only Person', [
  role(managementOrg, 'Chief Executive Officer', 'executive')
]);
const people = [...board, ...management, boardCeo, chair, managementOnly,
  person('departed', 'Departed Person', [role(primaryOrg, 'Director', 'board', {is_current: false, year_to: '2025'})])
];

(async () => {
  const browser = await chromium.launch({headless: true, executablePath: process.env.S12_CHROMIUM});
  try {
    const context = await browser.newContext({viewport: {width: 1440, height: 1000}});
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await context.addInitScript(() => {
      localStorage.setItem('pb_token', 'fixture-token');
      localStorage.setItem('pb_user', JSON.stringify({id: 'fixture-user', email: 'fixture@example.org', name: 'Fixture'}));
    });
    await context.route('**/*', async route => {
      const req = route.request(), url = new URL(req.url());
      if (url.origin === config.url) return route.continue();
      if (url.origin !== 'http://127.0.0.1:8095') return route.abort();
      const reply = (body, status = 200) => route.fulfill({status, json: body,
        headers: {'Access-Control-Allow-Origin': config.url,
                  'Access-Control-Allow-Headers': 'authorization,content-type'}});
      if (req.method() === 'OPTIONS') return reply({});
      assert.equal(req.headers().authorization, 'Bearer fixture-token');
      assert.equal(req.method(), 'GET', 'Company profile should only read data');
      let items;
      if (url.pathname === '/api/collections/people/records') {
        const filter = url.searchParams.get('filter');
        if (!filter && url.searchParams.get('fields') === 'updated') {
          items = [{updated: '2026-10-31 00:00:00.000Z'}];
        } else {
          const match = /^roles ~ "(ORG\d+)"$/.exec(filter || '');
          assert.ok(match, 'Expected an exact company people query');
          items = people.filter(p => p.roles.some(r => r.org_id === match[1]));
        }
      } else if (url.pathname === '/api/collections/organisations/records') {
        const match = /^org_id="(ORG\d+)"$/.exec(url.searchParams.get('filter') || '');
        assert.ok(match, 'Expected an exact company query');
        items = [{id: match[1], org_id: match[1], name: 'Synthetic Company', country: 'Malaysia'}];
      } else if (url.pathname === '/api/collections/site_datasets/records') {
        const match = /^key="(succession|company_news)"$/.exec(url.searchParams.get('filter') || '');
        assert.ok(match, 'Expected a known optional report query');
        items = [{key: match[1], payload: match[1] === 'succession' ? {roles: []} : {}}];
      } else {
        throw new Error('Unexpected API request: ' + url.pathname);
      }
      return reply({items, totalItems: items.length, totalPages: 1, page: 1});
    });

    const tabs = ['board', 'mgmt', 'other'];
    const tab = group => page.locator('#people-tab-' + group);
    const rows = () => page.locator('#people tr');
    const numbers = () => rows().evaluateAll(elements => elements.map(row => row.cells[0].textContent.trim()));
    async function assertSelected(group, focused = false) {
      for (const key of tabs) {
        assert.equal(await tab(key).getAttribute('role'), 'tab');
        assert.equal(await tab(key).getAttribute('aria-selected'), String(key === group));
        assert.equal(await tab(key).getAttribute('tabindex'), key === group ? '0' : '-1');
        assert.equal(await tab(key).getAttribute('aria-controls'), 'people-panel');
      }
      assert.equal(await page.locator('#people-panel').getAttribute('role'), 'tabpanel');
      assert.equal(await page.locator('#people-panel').getAttribute('aria-labelledby'), 'people-tab-' + group);
      if (focused) assert.equal(await page.evaluate(() => document.activeElement.id), 'people-tab-' + group);
    }
    async function openCompany(org) {
      await page.goto(config.url + '/company-profile.html?org=' + org);
      await page.locator('#main').waitFor({state: 'visible'});
    }

    await openCompany(primaryOrg);
    assert.equal(await page.locator('#people-tabs').getAttribute('role'), 'tablist', 'People groups should be accessible tabs');
    assert.match(await tab('board').innerText(), /Board\s*\(12\)/);
    assert.match(await tab('mgmt').innerText(), /Management\s*\(3\)/);
    assert.match(await tab('other').innerText(), /Other\s*\(0\)/);
    assert.equal(await page.locator('#count').innerText(), '15 people');
    await assertSelected('board');
    assert.deepEqual(await page.locator('#people-table thead th').allTextContents(), ['No.', 'Name', 'Role', 'Since', 'Age', 'Career stage']);
    assert.deepEqual(await numbers(), Array.from({length: 10}, (_, i) => String(i + 1)));
    assert.equal(await page.locator('#people a').first().innerText(), chair.full_name, 'Chairman ranking should be retained');
    assert.equal(await page.locator('#people a').nth(1).innerText(), boardCeo.full_name, 'Executive ranking should be retained');
    assert.equal(await page.locator('#people a').first().getAttribute('href'), 'profile.html?id=' + encodeURIComponent(chair.slug));
    assert.equal(await page.locator('#people img').count(), 0, 'Names must remain escaped');
    assert.equal(await page.evaluate(() => window.testXss), undefined);
    assert.equal(await page.locator('#people-prev').isDisabled(), true);
    assert.equal(await page.locator('#people-next').isDisabled(), false);
    assert.match(await page.locator('#people-range').innerText(), /1\s*[–-]\s*10\s+of\s+12/);

    await page.locator('#people-next').click();
    assert.deepEqual(await numbers(), ['11', '12']);
    assert.equal(await page.locator('#people-prev').isDisabled(), false);
    assert.equal(await page.locator('#people-next').isDisabled(), true);
    assert.match(await page.locator('#people-range').innerText(), /11\s*[–-]\s*12\s+of\s+12/);
    await page.locator('#people-prev').click();
    assert.deepEqual(await numbers(), Array.from({length: 10}, (_, i) => String(i + 1)));
    await page.locator('#people-next').click();

    await tab('mgmt').click();
    await assertSelected('mgmt');
    assert.deepEqual(await numbers(), ['1', '2', '3']);
    assert.equal(await page.locator('#people a').first().innerText(), 'Zoe Chief');
    assert.equal(await page.locator('#people-prev').isDisabled(), true);
    assert.equal(await page.locator('#people-next').isDisabled(), true);
    assert.match(await page.locator('#people-range').innerText(), /1\s*[–-]\s*3\s+of\s+3/);
    await tab('board').click();
    assert.deepEqual(await numbers(), Array.from({length: 10}, (_, i) => String(i + 1)), 'Changing tabs resets the page');

    await tab('other').click();
    await assertSelected('other');
    assert.equal(await rows().count(), 1);
    assert.equal(await page.locator('#people td').getAttribute('colspan'), '6');
    assert.match(await rows().innerText(), /no.*(people|roles)/i);
    assert.equal(await page.locator('#people-prev').isDisabled(), true);
    assert.equal(await page.locator('#people-next').isDisabled(), true);

    await tab('board').focus();
    await page.keyboard.press('ArrowRight');
    await assertSelected('mgmt', true);
    await page.keyboard.press('End');
    await assertSelected('other', true);
    await page.keyboard.press('ArrowRight');
    await assertSelected('board', true);
    await page.keyboard.press('ArrowLeft');
    await assertSelected('other', true);
    await page.keyboard.press('Home');
    await assertSelected('board', true);
    await page.setViewportSize({width: 390, height: 844});
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), 'Mobile page should not overflow horizontally');
    await page.locator('#people-next').click();
    assert.deepEqual(await numbers(), ['11', '12'], 'Pagination remains usable on mobile');

    await openCompany(managementOrg);
    await assertSelected('mgmt');
    assert.match(await tab('board').innerText(), /Board\s*\(0\)/);
    assert.match(await tab('mgmt').innerText(), /Management\s*\(1\)/);
    assert.deepEqual(await numbers(), ['1']);
    assert.equal(await page.locator('#people a').innerText(), managementOnly.full_name);
    await openCompany(emptyOrg);
    await assertSelected('board');
    assert.equal(await page.locator('#count').innerText(), '0 people');
    assert.equal(await page.locator('#people td').getAttribute('colspan'), '6');
    assert.match(await rows().innerText(), /no.*(people|roles)/i);
    assert.equal(await page.locator('#people-prev').isDisabled(), true);
    assert.equal(await page.locator('#people-next').isDisabled(), true);
    assert.deepEqual(errors, [], 'Company-profile scripts should run without browser errors');
    console.log('Company-profile tabs, pagination, keyboard access and mobile checks passed');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });

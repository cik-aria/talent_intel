const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const helperPath = path.join(__dirname, '../public/profile-facts.js');
function helpers(now) {
  const context = {Intl};
  if (now) {
    context.Date = class extends Date {
      constructor(...args) { super(...(args.length ? args : [now])); }
      static now() { return Date.parse(now); }
    };
  }
  vm.createContext(context);
  if (fs.existsSync(helperPath)) vm.runInContext(fs.readFileSync(helperPath, 'utf8'), context);
  return context;
}

test('formats a complete explicit birth date without timezone conversion', () => {
  const h = helpers();
  const actual = h.talentBirthDate('1959-05-04', '2026-10-31');
  assert.equal(actual.iso, '1959-05-04');
  assert.equal(actual.label, '4 May 1959');
});

test('rejects missing, partial, invalid calendar and future birth dates', () => {
  const h = helpers();
  for (const value of [undefined, null, '', 1959, {}, '1959', '1959-05', '4 May 1959',
    '1959-5-04', '1959-05-4', '1900-02-29', '2024-02-30', '2026-13-01',
    '0000-01-01', '2026-11-01', '1959-05-04T00:00:00Z']) {
    assert.equal(h.talentBirthDate(value, '2026-10-31'), null, String(value));
  }
  assert.equal(h.talentBirthDate('2000-02-29', '2026-10-31').label, '29 February 2000');
  assert.equal(h.talentBirthDate('2026-10-31', '2026-10-31').iso, '2026-10-31');
});

test('uses the Malaysia calendar day by default at a UTC birthday boundary', () => {
  const h = helpers('2026-05-03T16:30:00Z');
  assert.equal(h.talentAge({date_of_birth: '1959-05-04'}), 67);
  assert.equal(h.talentBirthDate('2026-05-04').label, '4 May 2026');
  assert.equal(h.talentBirthDate('2026-05-05'), null);
});

test('calculates completed age around birthdays and prefers DOB over estimates', () => {
  const h = helpers();
  const person = {date_of_birth: '1959-05-04', estimated_age: 80, age_valid_year: 2020};
  assert.equal(h.talentAge(person, '2026-05-03'), 66);
  assert.equal(h.talentAge(person, '2026-05-04'), 67);
  assert.equal(h.talentAge(person, '2026-05-05'), 67);
  assert.equal(h.talentAge({date_of_birth: '2000-02-29'}, '2025-02-28'), 24);
  assert.equal(h.talentAge({date_of_birth: '2000-02-29'}, '2025-03-01'), 25);
  assert.equal(h.talentAge({date_of_birth: '2000-02-29'}, '2024-02-29'), 24);
});

test('retains dated legacy age fallback without inferring a birth date', () => {
  const h = helpers();
  const person = {estimated_age: 60, age_valid_year: 2024};
  assert.equal(h.talentAge(person, '2026-10-31'), 62);
  assert.equal(h.talentAge({estimated_age: '60', age_valid_year: '2024'}, '2026-10-31'), 62);
  assert.equal(h.talentAge({estimated_age: 60}, '2026-10-31'), 60);
  assert.equal(h.talentAge({estimated_age: 60, age_valid_year: 2030}, '2026-10-31'), 60);
  assert.equal(h.talentAge({...person, date_of_birth: '2027-01-01'}, '2026-10-31'), 62);
  assert.equal(h.talentAge({...person, date_of_birth: '2000-02-30'}, '2026-10-31'), 62);
  assert.equal(h.talentBirthDate(person.date_of_birth, '2026-10-31'), null);
});

test('handles malformed records, ages and today arguments without throwing', () => {
  const h = helpers();
  for (const person of [null, undefined, {}, '', false, {estimated_age: 0},
    {estimated_age: -3}, {estimated_age: Infinity}, {estimated_age: NaN},
    {estimated_age: true}, {estimated_age: 'unknown'}, {estimated_age: 60.5}]) {
    assert.equal(h.talentAge(person, '2026-10-31'), null);
  }
  assert.equal(h.talentAge({date_of_birth: '1959-05-04'}, 'bad'), null);
  assert.equal(h.talentBirthDate('1959-05-04', '2026-02-30'), null);
});

test('does not mutate frozen records when deriving age or freshness', () => {
  const h = helpers();
  const person = Object.freeze({date_of_birth: '1959-05-04', estimated_age: 60,
    age_valid_year: 2024, updated: '2026-10-31 00:00:00.000Z', last_updated: '2026-10-01'});
  const before = JSON.stringify(person);
  assert.equal(h.talentAge(person, '2026-10-31'), 67);
  assert.equal(h.talentLatestUpdated(person), '2026-10-31');
  assert.equal(JSON.stringify(person), before);
});

test('shows the latest valid canonical timestamp or source update date', () => {
  const h = helpers();
  assert.equal(h.talentLatestUpdated({updated: '2026-10-31 00:31:15.123Z', last_updated: '2026-10-02'}), '2026-10-31');
  assert.equal(h.talentLatestUpdated({updated: '2026-10-01T00:00:00Z', last_updated: '2026-10-02'}), '2026-10-02');
  assert.equal(h.talentLatestUpdated({updated: '2026-10-31T00:00:00Z'}), '2026-10-31');
  assert.equal(h.talentLatestUpdated({last_updated: '2026-10-02'}), '2026-10-02');
});

test('ignores malformed freshness dates instead of normalizing impossible dates', () => {
  const h = helpers();
  for (const person of [null, undefined, {}, {updated: 2026}, {updated: 'tomorrow'},
    {updated: '2026-02-30'}, {updated: '2026-02-30T00:00:00Z'},
    {updated: '2026-10-31T25:00:00Z'}, {last_updated: '2026-10'}]) {
    assert.equal(h.talentLatestUpdated(person), '');
  }
  assert.equal(h.talentLatestUpdated({updated: 'bad', last_updated: '2026-10-02'}), '2026-10-02');
});

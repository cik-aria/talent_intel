const test = require('node:test');
const assert = require('node:assert/strict');
const P = require('../public/papers-core.js');

const person = (o = {}) => ({id: 'p1', slug: 'a_person', full_name: 'Test Person One', honorifics: 'Tan Sri', date_of_birth: '1965-06-01',
  roles: [{is_current: true, organization: 'Example Bhd', role_title: 'Chairman'}, {is_current: false, organization: 'Old Co', role_title: 'CEO'}],
  num_current_boards: 3, industry_experience: ['Banking/Finance'], availability_signal: 'Available', is_chairman: true, updated: '2026-09-01 00:00:00.000Z', ...o});
const ageOf = (p, today) => (p.date_of_birth ? 2026 - Number(p.date_of_birth.slice(0, 4)) : (Number(p.estimated_age) || null));

test('facts come from the profile and only current roles are listed', () => {
  const f = P.factsFrom(person(), ageOf, '2026-11-30');
  assert.equal(f.age, 61); assert.equal(f.ageBasis, 'date of birth');
  assert.deepEqual(f.current, [{org: 'Example Bhd', title: 'Chairman'}]);
  assert.equal(f.boards, 3); assert.equal(f.chairman, true);
});

test('an estimated age is marked as an estimate, and no age is a TO CONFIRM', () => {
  const est = P.factsFrom(person({date_of_birth: '', estimated_age: '63'}), ageOf);
  assert.equal(est.ageBasis, 'estimate'); assert.match(P.factLines(est)[0], /^Age: ~63 \(estimate\)/);
  const none = P.factsFrom(person({date_of_birth: '', estimated_age: '0'}), ageOf);
  assert.equal(none.age, null); assert.equal(P.factLines(none)[0], 'Age: ' + P.TO_CONFIRM);
});

test('missing facts are flagged, never guessed', () => {
  const lines = P.factLines(P.factsFrom({id: 'x'}, ageOf));
  assert.ok(lines.every(l => l.includes(P.TO_CONFIRM) || l.includes('Current boards')));
  assert.match(lines[2], /TO CONFIRM/);
});

test('candidates are added once and capped', () => {
  const paper = P.newPaper({title: 'T', role: 'R'});
  assert.equal(P.addCandidate(paper, P.candidateFrom(person(), ageOf)), true);
  assert.equal(P.addCandidate(paper, P.candidateFrom(person(), ageOf)), false);
  assert.throws(() => P.addCandidate(paper, {}), /profile id/);
  for (let i = 0; i < 19; i++) P.addCandidate(paper, P.candidateFrom(person({id: 'q' + i}), ageOf));
  assert.throws(() => P.addCandidate(paper, P.candidateFrom(person({id: 'over'}), ageOf)), /at most 20/);
});

test('criteria: unique names, limits, and removal clears their ratings', () => {
  const paper = P.newPaper({title: 'T', role: 'R'});
  P.addCandidate(paper, P.candidateFrom(person(), ageOf));
  paper.candidates[0].ratings.c1 = 'High';
  assert.throws(() => P.addCriterion(paper, 'sector experience'), /already/);
  assert.throws(() => P.addCriterion(paper, '  '), /name/);
  const id = P.addCriterion(paper, 'Aviation');
  assert.equal(id, 'c5');
  P.removeCriterion(paper, 'c1');
  assert.equal(paper.candidates[0].ratings.c1, undefined);
});

test('a paper cannot be finalised until tiers and overall ratings are chosen; ratings left blank only warn', () => {
  const paper = P.newPaper({title: 'T', role: 'R'});
  assert.equal(P.review(paper).ready, false);
  P.addCandidate(paper, P.candidateFrom(person(), ageOf));
  let r = P.review(paper);
  assert.equal(r.ready, false); assert.ok(r.problems.some(p => /tier/.test(p)) && r.problems.some(p => /overall/.test(p)));
  paper.candidates[0].tier = '1'; paper.candidates[0].overall = 'HIGH';
  r = P.review(paper);
  assert.equal(r.ready, true); assert.ok(r.warnings.some(w => /rating/.test(w)));
});

test('finalising freezes a copy: later changes to the draft do not reach it', () => {
  const paper = P.newPaper({title: 'T', role: 'R'});
  P.addCandidate(paper, P.candidateFrom(person(), ageOf));
  Object.assign(paper.candidates[0], {tier: '1', overall: 'HIGH'});
  const final = P.finalise(paper, '2026-11-30T01:00:00Z', 'a@example.com');
  paper.candidates[0].name = 'Changed'; paper.candidates[0].facts.age = 99;
  assert.equal(final.candidates[0].name, 'Test Person One'); assert.equal(final.candidates[0].facts.age, 61);
  assert.equal(final.finalisedAt, '2026-11-30T01:00:00Z');
  assert.throws(() => P.finalise(P.newPaper(), 'now', 'x'), /title/);
});

test('clean drops anything a paper may not hold', () => {
  const p = P.clean({title: 'T', role: 'R', criteria: [{id: 'c1', label: 'A'}, {label: ''}],
    candidates: [{id: 'p1', name: 'N', tier: '9', overall: 'MAYBE', ratings: {c1: 'High', c2: 'Great'}}, {name: 'no id'}], questions: ['q', '', 7]});
  assert.equal(p.candidates.length, 1); assert.equal(p.candidates[0].tier, ''); assert.equal(p.candidates[0].overall, '');
  assert.deepEqual(p.candidates[0].ratings, {c1: 'High'}); assert.deepEqual(p.questions, [{group: '', text: 'q'}]); assert.equal(p.criteria.length, 1);
  assert.equal(P.clean(null).criteria.length, 4);
});

test('tiers group candidates, and memberIds lists them for the profile link', () => {
  const paper = P.newPaper({title: 'T', role: 'R'});
  P.addCandidate(paper, P.candidateFrom(person(), ageOf)); P.addCandidate(paper, P.candidateFrom(person({id: 'p2'}), ageOf));
  paper.candidates[0].tier = '1'; paper.candidates[1].tier = '3';
  const t = P.tiers(paper);
  assert.equal(t[0].candidates.length, 1); assert.equal(t[2].candidates[0].id, 'p2'); assert.equal(P.memberIds(paper), 'p1 p2');
});

// ── less typing ──────────────────────────────────────────────────────────────
const cand = (extra = {}) => ({id: 'p1', name: 'Test Person', honorifics: 'Tan Sri', facts: {age: 61, ageBasis: 'date of birth', current: [{org: 'Example Bhd', title: 'Chairman'}], boards: 2, sectors: ['Banking/Finance'], availability: 'Available'}, ratings: {}, fits: {}, overall: '', tier: '', ...extra});

test('starter scope uses the role and organisation, and is empty without a role', () => {
  assert.match(P.defaultScope('Chairman', 'Example Bhd'), /role of Chairman at Example Bhd/);
  assert.equal(P.defaultScope('', 'Example Bhd'), '');
});

test('profile blocks come from the profile and unknowns are flagged; strengths and watch points are never drafted', () => {
  const full = cand({facts: {age: 61, current: [{org: 'Example Bhd', title: 'Chairman'}, {org: 'Other Bhd', title: 'Director'}], background: 'Career text.', education: 'A degree.'}});
  assert.deepEqual(P.draftBlocks(full), {positions: 'Chairman, Example Bhd; Director, Other Bhd', background: 'Career text.', education: 'A degree.'});
  const empty = P.draftBlocks({name: 'Nobody', facts: {}});
  assert.deepEqual(empty, {positions: P.TO_CONFIRM, background: P.TO_CONFIRM, education: P.TO_CONFIRM});
  assert.ok(!('strengths' in empty) && !('watch' in empty));
});

test('filling blocks leaves anything already written alone', () => {
  const c = cand({facts: {current: [{org: 'X', title: 'Chair'}], background: 'From profile.', education: 'Degree.'}, positions: '', background: 'My own words.', education: ''});
  assert.equal(P.fillBlocks(c), 2);
  assert.equal(c.background, 'My own words.'); assert.equal(c.positions, 'Chair, X'); assert.equal(c.education, 'Degree.');
  assert.equal(P.fillBlocks(c), 0);
});

test('facts carry the career background and education from the profile', () => {
  const f = P.factsFrom({career_trajectory_summary: 'Career.', education_summary: 'Degree.'}, ageOf);
  assert.equal(f.background, 'Career.'); assert.equal(f.education, 'Degree.');
  assert.equal(P.factsFrom({}, ageOf).background, '');
});

test('overall is suggested from the persons own ratings, and only when enough are set', () => {
  const paper = P.newPaper({title: 'T', role: 'R'});          // 4 criteria
  const c = cand({ratings: {c1: 'Very High', c2: 'Very High', c3: 'High'}});
  assert.equal(P.suggestOverall(paper, c), 'VERY HIGH');
  assert.equal(P.suggestOverall(paper, cand({ratings: {c1: 'High', c2: 'Medium'}})), 'HIGH');
  assert.equal(P.suggestOverall(paper, cand({ratings: {c1: 'Low', c2: 'Medium'}})), 'MODERATE');
  assert.equal(P.suggestOverall(paper, cand({ratings: {c1: 'Low', c2: 'Low'}})), 'LOW');
  assert.equal(P.suggestOverall(paper, cand({ratings: {c1: 'High'}})), '', 'fewer than half rated: no suggestion');
});

test('applying suggestions fills blanks only and never overwrites a choice', () => {
  const paper = P.newPaper({title: 'T', role: 'R'});
  paper.candidates = [cand({id: 'a', ratings: {c1: 'Very High', c2: 'High', c3: 'High', c4: 'Very High'}}),
    cand({id: 'b', ratings: {c1: 'Low', c2: 'Low'}, overall: 'HIGH', tier: '1'}), cand({id: 'c'})];
  const n = P.applySuggestions(paper);
  assert.equal(paper.candidates[0].overall, 'VERY HIGH'); assert.equal(paper.candidates[0].tier, '1');
  assert.equal(paper.candidates[1].overall, 'HIGH'); assert.equal(paper.candidates[1].tier, '1', 'a chosen overall and tier stay');
  assert.equal(paper.candidates[2].overall, ''); assert.equal(paper.candidates[2].tier, '');
  assert.equal(n, 2);
});

test('duplicate keeps the setup but is always a new draft', () => {
  const paper = P.newPaper({title: 'Original', role: 'R'});
  P.addCandidate(paper, {id: 'a', name: 'A', facts: {}, ratings: {c1: 'High'}, tier: '1', overall: 'HIGH'});
  const done = P.finalise(paper, '2026-11-30T00:00:00Z', 'x@example.org');
  const copy = P.duplicate(done);
  assert.equal(copy.title, 'Copy of Original'); assert.equal(copy.finalisedAt, ''); assert.equal(copy.candidates[0].ratings.c1, 'High');
  copy.candidates[0].name = 'Changed'; assert.equal(done.candidates[0].name, 'A', 'the original is not touched');
  assert.equal(P.duplicate(done, 'Bursa version').title, 'Bursa version');
});

// ── round 1 ──────────────────────────────────────────────────────────────────
test('questions can be grouped, and earlier plain-text questions still load', () => {
  const p = P.clean({title: 'T', role: 'R', questions: ['old question', {group: 'On the appointment', text: 'new one'}, {group: 'x', text: ''}]});
  assert.deepEqual(p.questions, [{group: '', text: 'old question'}, {group: 'On the appointment', text: 'new one'}]);
  assert.ok(P.STANDARD_QUESTIONS.every(q => q.group === 'On the appointment' && q.text));
});

test('an earlier single profile text becomes the background, and the new blocks are kept', () => {
  const p = P.clean({title: 'T', role: 'R', candidates: [{id: 'a', name: 'A', profile: 'Old text.', strengths: 'S', watch: 'W', positions: 'P', education: 'E', pool: 'Existing'}]});
  const c = p.candidates[0];
  assert.deepEqual([c.background, c.strengths, c.watch, c.positions, c.education, c.pool], ['Old text.', 'S', 'W', 'P', 'E', 'Existing']);
});

test('matrix note and special note are kept and trimmed', () => {
  const p = P.clean({title: 'T', role: 'R', matrixNote: '  * note  ', specialNote: 'Advisory role.'});
  assert.equal(p.matrixNote, '* note'); assert.equal(p.specialNote, 'Advisory role.');
  assert.equal(P.newPaper().matrixNote, ''); assert.equal(P.newPaper().specialNote, '');
});

// ── round 2: other seats and scenarios ───────────────────────────────────────
function twoCandidatePaper() {
  const paper = P.newPaper({title: 'T', role: 'Chairman'});
  P.addCandidate(paper, cand({id: 'a', name: 'Alpha'})); P.addCandidate(paper, cand({id: 'b', name: 'Beta'}));
  return paper;
}

test('seats: named, unique, capped, and removing one clears its fits and scenario link', () => {
  const paper = twoCandidatePaper();
  const s1 = P.addSeat(paper, 'Prasarana Chairman'); const s2 = P.addSeat(paper, 'Bursa Chairman');
  assert.deepEqual([s1, s2], ['s1', 's2']);
  assert.throws(() => P.addSeat(paper, 'prasarana chairman'), /already/); assert.throws(() => P.addSeat(paper, ' '), /Name the seat/);
  P.addSeat(paper, 'Third');
  assert.throws(() => P.addSeat(paper, 'Fourth'), /at most 3/);
  paper.candidates[0].fits[s1] = 'HIGH'; const sc = paper.scenarios[P.addScenario(paper, 'Scenario A') && 0]; sc.seatId = s1;
  P.removeSeat(paper, s1);
  assert.equal(paper.candidates[0].fits[s1], undefined); assert.equal(paper.scenarios[0].seatId, '');
});

test('scenarios: titled, capped, with replacements taken only from the papers own candidates', () => {
  const paper = twoCandidatePaper();
  assert.throws(() => P.addScenario(paper, ''), /title/);
  const id = P.addScenario(paper, 'Scenario A: a second seat opens'); const sc = paper.scenarios[0];
  assert.equal(id, 'sc1');
  assert.equal(P.addReplacement(paper, sc, 'a'), true); assert.equal(P.addReplacement(paper, sc, 'a'), false);
  assert.throws(() => P.addReplacement(paper, sc, 'ghost'), /paper/);
  P.addScenario(paper, 'B'); P.addScenario(paper, 'C'); P.addScenario(paper, 'D');
  assert.throws(() => P.addScenario(paper, 'E'), /at most 4/);
});

test('a replacements fit starts from the candidates fit for that seat', () => {
  const paper = twoCandidatePaper(); const seat = P.addSeat(paper, 'Prasarana Chairman');
  paper.candidates[0].fits[seat] = 'VERY HIGH';
  P.addScenario(paper, 'A'); const sc = paper.scenarios[0]; sc.seatId = seat;
  P.addReplacement(paper, sc, 'a'); P.addReplacement(paper, sc, 'b');
  assert.equal(sc.replacements[0].fit, 'VERY HIGH'); assert.equal(sc.replacements[1].fit, '');
});

test('removing a candidate removes them from every scenario', () => {
  const paper = twoCandidatePaper(); P.addScenario(paper, 'A'); const sc = paper.scenarios[0];
  P.addReplacement(paper, sc, 'a'); P.addReplacement(paper, sc, 'b'); P.removeCandidate(paper, 'a');
  assert.deepEqual(sc.replacements.map(r => r.candidateId), ['b']);
});

test('domino rows are capped and can be removed with the scenario', () => {
  const paper = twoCandidatePaper(); P.addScenario(paper, 'A'); const sc = paper.scenarios[0];
  for (let i = 0; i < 10; i++) P.addDominoRow(sc);
  assert.throws(() => P.addDominoRow(sc), /at most 10/);
  P.removeScenario(paper, 'sc1'); assert.equal(paper.scenarios.length, 0);
});

test('clean keeps valid seats, fits and scenarios and drops anything that points nowhere', () => {
  const p = P.clean({title: 'T', role: 'R', seats: [{id: 's1', label: 'Seat one'}, {id: 's2', label: ''}],
    candidates: [{id: 'a', name: 'A', fits: {s1: 'HIGH', s9: 'HIGH', s1x: 'BAD'}}],
    scenarios: [{id: 'sc1', title: 'Scenario', seatId: 's1', replacements: [{candidateId: 'a', fit: 'HIGH', rationale: 'r'}, {candidateId: 'ghost', fit: 'HIGH'}],
      domino: [{seat: 'X', outgoing: 'Y', successor: 'Z', rationale: 'why'}], noteTitle: 'Why A', note: 'Because.'}, {id: 'sc2', title: ''}]});
  assert.deepEqual(p.seats, [{id: 's1', label: 'Seat one'}]);
  assert.deepEqual(p.candidates[0].fits, {s1: 'HIGH'});
  assert.equal(p.scenarios.length, 1); assert.equal(p.scenarios[0].replacements.length, 1); assert.equal(p.scenarios[0].seatId, 's1');
  assert.equal(p.scenarios[0].domino[0].successor, 'Z');
  assert.deepEqual(P.clean(null).scenarios, []); assert.deepEqual(P.clean({title: 'T'}).seats, []);
});

test('an older paper with no seats or scenarios still loads', () => {
  const p = P.clean({title: 'Old', role: 'R', candidates: [{id: 'a', name: 'A'}]});
  assert.deepEqual(p.seats, []); assert.deepEqual(p.scenarios, []); assert.deepEqual(p.candidates[0].fits, {});
});

test('review warns about a scenario with no replacements or an unfinished move, without blocking', () => {
  const paper = twoCandidatePaper(); paper.candidates.forEach(c => { c.tier = '1'; c.overall = 'HIGH'; });
  P.addScenario(paper, 'Scenario A'); P.addDominoRow(paper.scenarios[0]);
  const r = P.review(paper);
  assert.equal(r.ready, true);
  assert.ok(r.warnings.some(w => /no replacement/.test(w)) && r.warnings.some(w => /no seat or successor/.test(w)));
});

test('duplicate carries seats and scenarios into the new draft', () => {
  const paper = twoCandidatePaper(); P.addSeat(paper, 'Seat'); P.addScenario(paper, 'Scenario A');
  const copy = P.duplicate(paper);
  assert.equal(copy.seats.length, 1); assert.equal(copy.scenarios[0].title, 'Scenario A');
  copy.scenarios[0].title = 'Changed'; assert.equal(paper.scenarios[0].title, 'Scenario A');
});

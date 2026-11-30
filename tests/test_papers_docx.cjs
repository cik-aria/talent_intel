// The Word builder is tested with a stand-in for the docx library, so no package or network is needed.
const test = require('node:test');
const assert = require('node:assert/strict');
const P = require('../public/papers-core.js');
const X = require('../public/papers-docx.js');

function fakeDocx() {
  const mk = name => class { constructor(o) { this.kind = name; this.o = o; } };
  return {Paragraph: mk('p'), TextRun: mk('r'), Table: mk('t'), TableRow: mk('row'), TableCell: mk('c'), Document: mk('doc'), Header: mk('hd'), Footer: mk('ft'),
    WidthType: {PERCENTAGE: 'pct'}, ShadingType: {CLEAR: 'clear'}, HeadingLevel: {HEADING_1: 'h1', HEADING_2: 'h2'}, AlignmentType: {RIGHT: 'right', CENTER: 'center'}, PageNumber: {CURRENT: 'page'}};
}
function texts(node, out = []) {
  if (Array.isArray(node)) node.forEach(n => texts(n, out));
  else if (node && typeof node === 'object') {
    if (node.kind === 'r' && node.o && typeof node.o.text === 'string') out.push(node.o.text);
    Object.values(node).forEach(v => texts(v, out));
  }
  return out;
}
const ageOf = p => (p.date_of_birth ? 2026 - Number(p.date_of_birth.slice(0, 4)) : null);
function paper() {
  const p = P.newPaper({title: 'Example Succession', role: 'Chairman', organisation: 'Example Bhd', asOf: '2026-11-30'});
  P.addCandidate(p, P.candidateFrom({id: 'a1', slug: 'a1', full_name: 'Test Person', honorifics: 'Dato\'', date_of_birth: '1965-01-01'}, ageOf));
  Object.assign(p.candidates[0], {tier: '1', overall: 'HIGH', ratings: {c1: 'High'}, background: 'Line one.\nLine two.', positions: 'Chairman, Example Bhd', strengths: 'Strong on finance.', watch: 'Age.', note: 'Because of finance.', pool: 'Existing'});
  p.scope = 'Why this paper.'; p.questions = [{group: 'On the appointment', text: 'A question?'}]; p.tierNotes[1] = 'Because.';
  return p;
}

test('the document follows the board paper sections in order', () => {
  const all = texts(X.build(fakeDocx(), paper(), 'final'));
  const at = s => all.findIndex(t => t.includes(s));
  const order = ['1.  Scope', '2.  Candidate Matrix', '3.  Detailed Candidate Profiles', '4.  Recommendation', '5.  Key Questions'].map(at);
  assert.ok(order.every(i => i >= 0), 'every section is present');
  assert.deepEqual([...order].sort((a, b) => a - b), order);
  assert.ok(all.includes('EXAMPLE BHD') && all.includes('Example Succession'));
});

test('facts and unknowns reach the file; unknowns are flagged, not blank', () => {
  const all = texts(X.build(fakeDocx(), paper(), 'final'));
  assert.ok(all.includes('61'), 'age from the date of birth');
  assert.ok(all.some(t => t === P.TO_CONFIRM), 'unrated criteria show TO CONFIRM');
  assert.ok(all.includes('Line one.') && all.includes('Line two.'), 'profile text is split into paragraphs');
});

test('a draft is labelled and a final is not', () => {
  assert.ok(texts(X.build(fakeDocx(), paper(), 'draft')).some(t => /DRAFT/.test(t)));
  assert.ok(!texts(X.build(fakeDocx(), paper(), 'final')).some(t => /DRAFT/.test(t)));
});

test('file names are safe', () => {
  assert.equal(X.fileName({title: 'MAHB: Chairman / 2026!'}), 'mahb-chairman-2026');
  assert.equal(X.fileName({title: ''}), 'talent-sourcing-paper');
});

test('profile blocks, rationale, matrix notes, special note and grouped questions all reach the file', () => {
  const p = paper(); p.matrixNote = '* a matrix note'; p.specialNote = 'Advisory role recommended.';
  p.questions.push({group: 'On the scenarios', text: 'Second group question?'});
  const all = texts(X.build(fakeDocx(), p, 'final'));
  for (const label of ['Current positions', 'Career background', 'Education', 'Strengths for Chairman', 'Considerations / watch points']) assert.ok(all.includes(label), label);
  assert.ok(all.includes('Chairman, Example Bhd') && all.includes('Strong on finance.') && all.includes('Age.'));
  assert.ok(all.includes('Rationale') && all.includes('Because of finance.'), 'rationale per candidate in the tier table');
  assert.ok(all.some(t => t.startsWith('Notes on matrix: * a matrix note')));
  assert.ok(all.some(t => t.includes('Special note')) && all.some(t => t.includes('Advisory role recommended.')));
  assert.ok(all.includes('On the appointment') && all.includes('On the scenarios'), 'question group headings');
  assert.ok(all.includes('1.  A question?') && all.includes('2.  Second group question?'), 'questions numbered across groups');
  assert.ok(all.includes('Pool') && all.includes('Existing'), 'pool column appears when any candidate has a pool');
});

test('empty profile blocks are flagged, not left blank', () => {
  const p = P.newPaper({title: 'T', role: 'R'});
  P.addCandidate(p, P.candidateFrom({id: 'z', full_name: 'Zed'}, () => null));
  const all = texts(X.build(fakeDocx(), p, 'draft'));
  assert.ok(all.filter(t => t === P.TO_CONFIRM).length >= 5, 'unfilled blocks and unrated cells show TO CONFIRM');
});

function scenarioPaper() {
  const p = paper();
  P.addCandidate(p, P.candidateFrom({id: 'b1', slug: 'b1', full_name: 'Second Person', honorifics: 'Datuk', date_of_birth: '1970-01-01'}, ageOf));
  Object.assign(p.candidates[1], {tier: '2', overall: 'HIGH'});
  const seat = P.addSeat(p, 'Second Seat Chairman');
  p.candidates[0].fits[seat] = 'LOW'; p.candidates[1].fits[seat] = 'VERY HIGH';
  P.addScenario(p, 'Scenario A: the first candidate moves up'); const sc = p.scenarios[0];
  sc.seatId = seat; sc.intro = 'If the first candidate is appointed, the second seat opens.';
  P.addReplacement(p, sc, 'b1'); sc.replacements[0].rationale = 'Strong governance record.';
  P.addDominoRow(sc); Object.assign(sc.domino[0], {seat: 'Main chair', outgoing: 'Current chair', successor: 'Test Person', rationale: 'Best fit.'});
  sc.noteTitle = 'Why the second person'; sc.note = 'The case in brief.';
  return p;
}

test('extra seats add a fit column to the matrix', () => {
  const all = texts(X.build(fakeDocx(), scenarioPaper(), 'final'));
  assert.ok(all.includes('Second Seat Chairman fit'));
  assert.ok(all.includes('LOW') && all.includes('VERY HIGH'));
});

test('scenarios: replacement table, domino table and note box reach the file, in the right place', () => {
  const all = texts(X.build(fakeDocx(), scenarioPaper(), 'final'));
  const at = s => all.findIndex(t => t.includes(s));
  assert.ok(at('5.  Scenarios') > at('4.  Recommendation') && at('5.  Scenarios') < at('6.  Key Questions'), 'scenarios sit between the recommendation and the questions');
  for (const s of ['Scenario A: the first candidate moves up', 'If the first candidate is appointed', 'Second Seat Chairman replacement candidates', 'Datuk Second Person', 'Strong governance record.',
    'Recommended domino sequence', 'Main chair', 'Current chair', 'Best fit.']) assert.ok(all.some(t => t.includes(s)), s);
  assert.ok(all.some(t => t.includes('Why the second person')) && all.some(t => t.includes('The case in brief.')));
  assert.ok(all.includes('Scenario A'), 'summary table row');
});

test('without scenarios the questions stay section 5 and there is no scenarios section', () => {
  const all = texts(X.build(fakeDocx(), paper(), 'final'));
  assert.ok(all.some(t => t.startsWith('5.  Key Questions')) && !all.some(t => t.includes('Scenarios')));
});

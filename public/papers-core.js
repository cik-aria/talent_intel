/* Board paper logic: structure, evidence taken from a profile, readiness to finalise. No DOM and no network.
 *
 * A paper compares people for one role. Facts come from the profile and always carry what they are:
 * a missing fact is "[TO CONFIRM]", never a guess. Ratings, tiers and recommendations are set by a person.
 * A final paper keeps the facts as they were captured, so later profile changes never alter it. */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api; else root.PaperCore = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  const TO_CONFIRM = '[TO CONFIRM]';
  const RATINGS = ['Very High', 'High', 'Medium', 'Low'];
  const OVERALL = ['VERY HIGH', 'HIGH', 'MODERATE', 'LOW'];
  const TIERS = [
    {key: '1', label: 'Tier 1 — Highest overall suitability'},
    {key: '2', label: 'Tier 2 — Strong suitability (context-dependent)'},
    {key: '3', label: 'Tier 3 — Conditional / further due diligence required'},
    {key: 'x', label: 'Not recommended'}
  ];
  const DEFAULT_CRITERIA = ['Sector experience', 'Finance / capital markets', 'Governance track record', 'Availability'];
  const MAX_CRITERIA = 8, MAX_CANDIDATES = 20, MAX_SEATS = 3, MAX_SCENARIOS = 4, MAX_DOMINO = 10;

  const text = (v, max = 4000) => (typeof v === 'string' ? v.trim().slice(0, max) : '');
  const list = v => (Array.isArray(v) ? v : []);

  function newPaper({title = '', role = '', organisation = '', asOf = ''} = {}) {
    return {
      version: 1, title: text(title, 200), role: text(role, 200), organisation: text(organisation, 200), asOf: text(asOf, 10),
      scope: '', matrixNote: '', specialNote: '', seats: [], scenarios: [], criteria: DEFAULT_CRITERIA.map((label, i) => ({id: 'c' + (i + 1), label})),
      candidates: [], tierNotes: {1: '', 2: '', 3: ''}, questions: [], finalisedAt: '', finalisedBy: ''
    };
  }

  // What a profile says, as plain facts. `ageOf` is talentAge from profile-facts.js (date of birth first, else the estimate).
  function factsFrom(person, ageOf, today) {
    person = person || {};
    const age = ageOf ? ageOf(person, today) : null;
    const dob = typeof person.date_of_birth === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(person.date_of_birth);
    const roles = list(person.roles).filter(r => r && r.is_current);
    const current = roles.slice(0, 6).map(r => ({org: text(r.organization, 160), title: text(r.role_title || r.primary_role, 200)}));
    const boards = Number.isFinite(Number(person.num_current_boards)) && person.num_current_boards !== '' ? Number(person.num_current_boards) : null;
    const sectors = list(person.industry_experience).filter(s => typeof s === 'string').slice(0, 8);
    return {
      age: Number.isInteger(age) && age > 0 ? age : null,
      ageBasis: Number.isInteger(age) && age > 0 ? (dob ? 'date of birth' : 'estimate') : '',
      current, boards, chairman: person.is_chairman === true || person.is_chairman === 'True',
      sectors, availability: text(person.availability_signal, 200),
      yearsExperience: Number(person.years_total_experience) > 0 ? Number(person.years_total_experience) : null,
      background: text(person.career_trajectory_summary, 1500), education: text(person.education_summary, 600),
      profileUpdated: text(person.updated, 40)
    };
  }

  // The lines shown under a candidate (matrix tooltip, profile block, Word file). Unknowns are flagged, not omitted.
  function factLines(f) {
    f = f || {};
    return [
      'Age: ' + (f.age ? (f.ageBasis === 'estimate' ? '~' : '') + f.age + (f.ageBasis ? ' (' + f.ageBasis + ')' : '') : TO_CONFIRM),
      'Current roles: ' + (list(f.current).length ? f.current.map(r => [r.title, r.org].filter(Boolean).join(', ')).join('; ') : TO_CONFIRM),
      'Current boards: ' + (f.boards === null || f.boards === undefined ? TO_CONFIRM : f.boards),
      'Sectors: ' + (list(f.sectors).length ? f.sectors.join(', ') : TO_CONFIRM),
      'Availability: ' + (f.availability || TO_CONFIRM)
    ];
  }

  function candidateFrom(person, ageOf, today) {
    return {
      id: text(person && person.id, 40), slug: text(person && (person.slug || person.id), 160),
      name: text(person && person.full_name, 200), honorifics: text(person && person.honorifics, 120),
      pool: '', facts: factsFrom(person, ageOf, today), ratings: {}, fits: {}, overall: '', tier: '', note: '',
      positions: '', background: '', education: '', strengths: '', watch: ''
    };
  }

  function addCandidate(paper, cand) {
    if (!cand || !cand.id) throw new Error('A candidate needs a profile id.');
    if (paper.candidates.some(c => c.id === cand.id)) return false;
    if (paper.candidates.length >= MAX_CANDIDATES) throw new Error('A paper holds at most ' + MAX_CANDIDATES + ' candidates.');
    paper.candidates.push(cand); return true;
  }
  function removeCandidate(paper, id) {
    paper.candidates = paper.candidates.filter(c => c.id !== id);
    paper.scenarios.forEach(s => { s.replacements = s.replacements.filter(r => r.candidateId !== id); });
  }

  // other seats and scenarios
  // A paper is about one role. When filling it would leave another seat empty, the paper can name those other seats,
  // rate each candidate for them (fits), and set out a scenario: who could fill the second seat, and the sequence of moves.
  const nextId = (items, prefix) => prefix + (Math.max(0, ...items.map(i => Number(String(i.id).slice(prefix.length)) || 0)) + 1);

  function addSeat(paper, label) {
    label = text(label, 120);
    if (!label) throw new Error('Name the seat, for example "Prasarana Chairman".');
    if (paper.seats.length >= MAX_SEATS) throw new Error('A paper holds at most ' + MAX_SEATS + ' other seats.');
    if (paper.seats.some(s => s.label.toLowerCase() === label.toLowerCase())) throw new Error('That seat is already in the paper.');
    const id = nextId(paper.seats, 's'); paper.seats.push({id, label}); return id;
  }
  function removeSeat(paper, id) {
    paper.seats = paper.seats.filter(s => s.id !== id);
    paper.candidates.forEach(c => { delete c.fits[id]; });
    paper.scenarios.forEach(s => { if (s.seatId === id) s.seatId = ''; });
  }

  function addScenario(paper, title) {
    title = text(title, 200);
    if (!title) throw new Error('Give the scenario a title, for example "Scenario A: the incoming chair leaves another seat empty".');
    if (paper.scenarios.length >= MAX_SCENARIOS) throw new Error('A paper holds at most ' + MAX_SCENARIOS + ' scenarios.');
    const id = nextId(paper.scenarios, 'sc');
    paper.scenarios.push({id, title, seatId: '', intro: '', replacements: [], domino: [], noteTitle: '', note: ''}); return id;
  }
  function removeScenario(paper, id) { paper.scenarios = paper.scenarios.filter(s => s.id !== id); }

  // A replacement is one of the paper's own candidates, with a fit for the seat and the reason. The fit starts from the
  // candidate's fit for that seat if one was set, and can be changed.
  function addReplacement(paper, sc, candidateId) {
    const c = paper.candidates.find(x => x.id === candidateId);
    if (!c) throw new Error('Choose one of the paper\'s candidates.');
    if (sc.replacements.some(r => r.candidateId === candidateId)) return false;
    sc.replacements.push({candidateId, fit: (sc.seatId && c.fits[sc.seatId]) || '', rationale: ''}); return true;
  }
  function removeReplacement(sc, candidateId) { sc.replacements = sc.replacements.filter(r => r.candidateId !== candidateId); }

  function addDominoRow(sc) {
    if (sc.domino.length >= MAX_DOMINO) throw new Error('A scenario holds at most ' + MAX_DOMINO + ' moves.');
    sc.domino.push({seat: '', outgoing: '', successor: '', rationale: ''});
  }


  function addCriterion(paper, label) {
    label = text(label, 80);
    if (!label) throw new Error('Give the criterion a name.');
    if (paper.criteria.length >= MAX_CRITERIA) throw new Error('A paper holds at most ' + MAX_CRITERIA + ' criteria.');
    if (paper.criteria.some(c => c.label.toLowerCase() === label.toLowerCase())) throw new Error('That criterion is already in the paper.');
    const n = Math.max(0, ...paper.criteria.map(c => Number(c.id.slice(1)) || 0)) + 1;
    paper.criteria.push({id: 'c' + n, label}); return 'c' + n;
  }
  function removeCriterion(paper, id) {
    paper.criteria = paper.criteria.filter(c => c.id !== id);
    paper.candidates.forEach(c => { delete c.ratings[id]; });
  }

  // What stops a paper being finalised. Warnings do not block; problems do.
  function review(paper) {
    const problems = [], warnings = [];
    if (!text(paper.title)) problems.push('Give the paper a title.');
    if (!text(paper.role)) problems.push('Name the role the paper is about.');
    if (!paper.candidates.length) problems.push('Add at least one candidate.');
    paper.candidates.forEach(c => {
      if (!c.tier) problems.push(c.name + ': choose a tier.');
      if (!c.overall) problems.push(c.name + ': choose an overall suitability.');
      const unrated = paper.criteria.filter(k => !c.ratings[k.id]).length;
      if (unrated) warnings.push(c.name + ': ' + unrated + ' criterion' + (unrated > 1 ? ' ratings' : ' rating') + ' not set.');
      if (!c.facts || c.facts.age === null) warnings.push(c.name + ': age is ' + TO_CONFIRM + '.');
    });
    paper.scenarios.forEach(s => {
      if (!s.replacements.length) warnings.push(s.title + ': no replacement candidates listed.');
      if (s.domino.some(r => !r.seat || !r.successor)) warnings.push(s.title + ': a move in the sequence has no seat or successor.');
    });
    return {problems, warnings, ready: problems.length === 0};
  }

  function tiers(paper) {
    return TIERS.map(t => ({...t, note: t.key === 'x' ? '' : (paper.tierNotes[t.key] || ''), candidates: paper.candidates.filter(c => c.tier === t.key)}));
  }

  const memberIds = paper => paper.candidates.map(c => c.id).join(' ');

  function finalise(paper, now, by) {
    const r = review(paper);
    if (!r.ready) throw new Error(r.problems[0]);
    return {...JSON.parse(JSON.stringify(paper)), finalisedAt: text(now, 40), finalisedBy: text(by, 200)};
  }

  // Keep only what a paper is allowed to hold, whatever the page or an old record sends.
  function clean(raw) {
    const p = newPaper(raw || {});
    p.scope = text(raw && raw.scope, 6000);
    p.criteria = list(raw && raw.criteria).slice(0, MAX_CRITERIA).map((c, i) => ({id: text(c && c.id, 8) || 'c' + (i + 1), label: text(c && c.label, 80)})).filter(c => c.label);
    if (!p.criteria.length) p.criteria = newPaper().criteria;
    p.seats = list(raw && raw.seats).slice(0, MAX_SEATS).map((s, i) => ({id: text(s && s.id, 8) || 's' + (i + 1), label: text(s && s.label, 120)})).filter(s => s.label);
    p.candidates = list(raw && raw.candidates).slice(0, MAX_CANDIDATES).map(c => ({
      id: text(c.id, 40), slug: text(c.slug, 160), name: text(c.name, 200), honorifics: text(c.honorifics, 120), pool: text(c.pool, 80),
      facts: c.facts && typeof c.facts === 'object' ? c.facts : {}, ratings: Object.fromEntries(Object.entries(c.ratings || {}).filter(([, v]) => RATINGS.includes(v))),
      fits: Object.fromEntries(Object.entries(c.fits || {}).filter(([k, v]) => p.seats.some(s => s.id === k) && OVERALL.includes(v))),
      overall: OVERALL.includes(c.overall) ? c.overall : '', tier: TIERS.some(t => t.key === c.tier) ? c.tier : '',
      note: text(c.note, 2000), positions: text(c.positions, 1500), education: text(c.education, 800),
      background: text(c.background || c.profile, 4000),            // an earlier single profile text becomes the background
      strengths: text(c.strengths, 3000), watch: text(c.watch, 3000)
    })).filter(c => c.id);
    p.tierNotes = {1: text(raw && raw.tierNotes && raw.tierNotes[1], 3000), 2: text(raw && raw.tierNotes && raw.tierNotes[2], 3000), 3: text(raw && raw.tierNotes && raw.tierNotes[3], 3000)};
    const known = new Set(p.candidates.map(c => c.id));
    p.scenarios = list(raw && raw.scenarios).slice(0, MAX_SCENARIOS).map((s, i) => ({
      id: text(s && s.id, 8) || 'sc' + (i + 1), title: text(s && s.title, 200), intro: text(s && s.intro, 3000),
      seatId: p.seats.some(x => x.id === (s && s.seatId)) ? s.seatId : '',
      replacements: list(s && s.replacements).filter(r => r && known.has(r.candidateId)).slice(0, MAX_CANDIDATES)
        .map(r => ({candidateId: r.candidateId, fit: OVERALL.includes(r.fit) ? r.fit : '', rationale: text(r.rationale, 2000)})),
      domino: list(s && s.domino).slice(0, MAX_DOMINO).map(r => ({seat: text(r && r.seat, 160), outgoing: text(r && r.outgoing, 200), successor: text(r && r.successor, 200), rationale: text(r && r.rationale, 1500)})),
      noteTitle: text(s && s.noteTitle, 200), note: text(s && s.note, 4000)
    })).filter(s => s.title);
    p.matrixNote = text(raw && raw.matrixNote, 3000); p.specialNote = text(raw && raw.specialNote, 3000);
    p.questions = list(raw && raw.questions).map(q => typeof q === 'string' ? {group: '', text: text(q, 600)} : {group: text(q && q.group, 120), text: text(q && q.text, 600)})
      .filter(q => q.text).slice(0, 30);
    p.finalisedAt = text(raw && raw.finalisedAt, 40); p.finalisedBy = text(raw && raw.finalisedBy, 200);
    return p;
  }

  // less typing
  // Everything below proposes text or values for a person to keep, change or clear. None of it runs unless asked.

  // Opening text for a new paper, from the role and organisation already entered.
  function defaultScope(role, organisation) {
    role = text(role, 200); organisation = text(organisation, 200);
    if (!role) return '';
    return 'This paper identifies and evaluates candidates for the role of ' + role + (organisation ? ' at ' + organisation : '') +
      '. Each candidate is compared on the criteria below, using facts from their profile. The paper recommends candidates in tiers for the board to discuss.';
  }

  const STANDARD_QUESTIONS = [
    'Is the age profile of the recommended candidates acceptable for the expected term?',
    'Does the board prefer an experienced chair from the sector, or a strong generalist with governance experience?',
    'Are there conflicts of interest or board commitments that should be resolved before an approach?',
    'Should an adviser or deputy be appointed alongside the incoming appointee?'
  ].map(t => ({group: 'On the appointment', text: t}));

  // The three profile blocks that come from the profile itself. Only what the profile holds; unknowns say so.
  // Strengths and watch points are the assessor's judgement and are never drafted.
  function draftBlocks(c) {
    const f = (c && c.facts) || {};
    const roles = list(f.current).map(r => [r.title, r.org].filter(Boolean).join(', ')).filter(Boolean);
    return {
      positions: roles.length ? roles.join('; ') : TO_CONFIRM,
      background: f.background || TO_CONFIRM,
      education: f.education || TO_CONFIRM
    };
  }
  // Fill only the blocks that are still empty. Returns how many were filled.
  function fillBlocks(c) {
    const d = draftBlocks(c); let n = 0;
    for (const k of ['positions', 'background', 'education']) if (!c[k]) { c[k] = d[k]; n++; }
    return n;
  }

  // An overall rating worked out from the person's own criterion ratings. Needs at least half the criteria rated.
  const SCORE = {'Very High': 4, 'High': 3, 'Medium': 2, 'Low': 1};
  function suggestOverall(paper, c) {
    const rated = paper.criteria.map(k => SCORE[c.ratings[k.id]]).filter(Boolean);
    if (!rated.length || rated.length * 2 < paper.criteria.length) return '';
    const mean = rated.reduce((a, b) => a + b, 0) / rated.length;
    return mean >= 3.5 ? 'VERY HIGH' : mean >= 2.5 ? 'HIGH' : mean >= 1.5 ? 'MODERATE' : 'LOW';
  }
  const TIER_FOR = {'VERY HIGH': '1', 'HIGH': '2', 'MODERATE': '3', 'LOW': 'x'};
  // Fill blank overall and tier from the ratings. Anything already chosen is left alone. Returns how many cells were filled.
  function applySuggestions(paper) {
    let n = 0;
    for (const c of paper.candidates) {
      if (!c.overall) { const o = suggestOverall(paper, c); if (o) { c.overall = o; n++; } }
      if (!c.tier && c.overall) { c.tier = TIER_FOR[c.overall]; n++; }
    }
    return n;
  }

  // A new draft that reuses an earlier paper's setup: criteria, scope, questions and candidates (with their ratings), never its final state.
  function duplicate(paper, title) {
    const copy = clean(JSON.parse(JSON.stringify(paper)));
    copy.title = text(title || 'Copy of ' + paper.title, 200); copy.finalisedAt = ''; copy.finalisedBy = '';
    return copy;
  }

  return {TO_CONFIRM, RATINGS, OVERALL, TIERS, DEFAULT_CRITERIA, STANDARD_QUESTIONS, newPaper, factsFrom, factLines, candidateFrom, addCandidate, removeCandidate,
    addCriterion, removeCriterion, review, tiers, memberIds, finalise, clean, defaultScope, draftBlocks, fillBlocks, suggestOverall, applySuggestions, duplicate,
    addSeat, removeSeat, addScenario, removeScenario, addReplacement, removeReplacement, addDominoRow};
});

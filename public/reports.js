/* Board papers: list, builder and Word export. Permissions are enforced by PocketBase (board_papers rules):
 * anyone signed in can read, only an Admin can write, and only while the paper is a draft. */
(() => {
  'use strict';
  const C = PaperCore;
  const $ = id => document.getElementById(id);
  const PEOPLE_FIELDS = 'career_trajectory_summary,education_summary,id,slug,full_name,honorifics,date_of_birth,estimated_age,age_valid_year,roles,num_current_boards,industry_experience,availability_signal,is_chairman,years_total_experience,updated,merged_into,current_primary_org,current_primary_role';
  let rec = null, paper = null, dirty = false, saving = false;
  const user = () => pbGetUser() || {};
  const isAdmin = () => user().role === 'admin';
  const canEdit = () => isAdmin() && rec && rec.status === 'draft';

  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === false || v === null || v === undefined) continue;
      if (k.startsWith('on')) el.addEventListener(k.slice(2), v); else if (k === 'text') el.textContent = v; else el.setAttribute(k, v === true ? '' : v);
    }
    for (const kid of kids.flat()) if (kid !== null && kid !== undefined && kid !== false) el.append(kid);
    return el;
  }
  function notice(message, kind = '') { $('rp-notice').textContent = message; $('rp-notice').className = 'users-notice' + (kind ? ' ' + kind : ''); }
  const toLogin = () => location.replace('login.html?next=' + encodeURIComponent(location.pathname + location.search));

  async function api(path, method = 'GET', body) {
    const stamp = pbSessionStamp();
    const r = await fetch(PB_URL + '/api/collections/' + path, {method, cache: 'no-store',
      headers: {Authorization: 'Bearer ' + pbGetToken(), ...(body ? {'Content-Type': 'application/json'} : {})}, ...(body ? {body: JSON.stringify(body)} : {})});
    if (!pbSessionIsCurrent(stamp)) return null;
    let data = {}; try { data = await r.json(); } catch { /* empty */ }
    if (r.status === 401) { await pbClearAuth(); toLogin(); return null; }
    if (!r.ok) { const e = new Error(data.message || 'The request could not be completed.'); e.status = r.status; throw e; }
    return data;
  }
  const q = s => String(s).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  const dateLabel = v => { const d = new Date(String(v || '').replace(' ', 'T')); return Number.isNaN(d.getTime()) ? '–' : d.toLocaleDateString('en-MY', {day: 'numeric', month: 'short', year: 'numeric'}); };
  const today = () => new Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Kuala_Lumpur'}).format(new Date());

  // list
  async function showList() {
    $('rp-list').hidden = false;
    $('rp-new').disabled = !isAdmin();
    if (!isAdmin()) notice('You can read and export papers. Only an Admin can create or edit them.');
    const d = await api('board_papers/records?sort=-updated&perPage=100&fields=id,title,role,organisation,status,member_ids,updated');
    if (!d) return;
    $('rp-count').textContent = d.items.length;
    $('rp-rows').replaceChildren(...(d.items.length ? d.items.map(p => h('tr', {class: 'rp-open', tabindex: 0, onclick: () => open(p.id), onkeydown: e => { if (e.key === 'Enter') open(p.id); }},
      h('td', {}, h('span', {class: 'rp-name', text: p.title}), p.organisation ? h('small', {text: p.organisation}) : null), h('td', {text: p.role || '–'}),
      h('td', {}, h('span', {class: 'rp-status' + (p.status === 'final' ? ' final' : ''), text: p.status === 'final' ? 'Final' : 'Draft'})),
      h('td', {text: String((p.member_ids || '').split(' ').filter(Boolean).length)}), h('td', {text: dateLabel(p.updated)}),
      h('td', {}, isAdmin() && p.status === 'draft' ? h('button', {type: 'button', class: 'users-button users-danger', 'aria-label': 'Delete ' + p.title, onclick: e => { e.stopPropagation(); removePaper(p); }, text: 'Delete'}) : null)))
      : [h('tr', {}, h('td', {colspan: 6, text: 'No papers yet.'}))]));
  }
  const open = id => { location.href = 'reports.html?id=' + encodeURIComponent(id); };
  async function removePaper(p) {
    if (!confirm('Delete the draft "' + p.title + '"? This cannot be undone.')) return;
    try { await api('board_papers/records/' + encodeURIComponent(p.id), 'DELETE'); notice('Draft deleted.', 'success'); await showList(); }
    catch (e) { notice(e.status === 404 ? 'That paper cannot be deleted: it is final or already gone.' : e.message, 'error'); }
  }

  const dlg = $('rp-dialog');
  $('rp-new').addEventListener('click', () => { $('rp-n-asof').value = today(); $('rp-dialog-error').textContent = ''; dlg.showModal(); });
  $('rp-n-cancel').addEventListener('click', () => dlg.close());
  $('rp-form').addEventListener('submit', async e => {
    e.preventDefault();
    try {
      const p = C.newPaper({title: $('rp-n-title').value, role: $('rp-n-role').value, organisation: $('rp-n-org').value, asOf: $('rp-n-asof').value});
      p.scope = C.defaultScope(p.role, p.organisation);
      const r = await api('board_papers/records', 'POST', {title: p.title, role: p.role, organisation: p.organisation, status: 'draft', member_ids: '', data: p, created_by: user().email || ''});
      if (r) open(r.id);
    } catch (err) { $('rp-dialog-error').textContent = err.message; }
  });

  // editor
  async function showEditor(id) {
    let r;
    try { r = await api('board_papers/records/' + encodeURIComponent(id)); } catch (err) { notice(err.status === 404 ? 'That paper was not found.' : err.message, 'error'); return; }
    if (!r) return;
    rec = r; paper = C.clean(r.data); paper.title = r.title || paper.title; paper.role = r.role || paper.role; paper.organisation = r.organisation || paper.organisation;
    $('rp-edit').hidden = false;
    document.title = paper.title + ' — Talent Sourcing';
    bindMeta(); renderAll();
    const sl = readShortlists();
    $('rp-shortlist').append(...Object.keys(sl).map(n => h('option', {value: n, text: n + ' (' + (sl[n].members || []).length + ')'})));
  }
  function bindMeta() {
    const map = {'rp-title': 'title', 'rp-role': 'role', 'rp-org': 'organisation', 'rp-asof': 'asOf', 'rp-scope': 'scope', 'rp-matrix-note': 'matrixNote', 'rp-special': 'specialNote'};
    for (const [id, key] of Object.entries(map)) {
      $(id).value = paper[key] || '';
      $(id).disabled = !canEdit();
      $(id).addEventListener('input', () => { paper[key] = $(id).value; touch(); });
    }
  }
  function touch() { dirty = true; renderReview(); }
  function renderAll() {
    const edit = canEdit();
    $('rp-h1').textContent = paper.title || 'Paper';
    $('rp-sub').replaceChildren(h('span', {class: 'rp-status' + (rec.status === 'final' ? ' final' : ''), text: rec.status === 'final' ? 'Final' : 'Draft'}),
      ' ', document.createTextNode(rec.status === 'final' ? 'Finalised ' + dateLabel(paper.finalisedAt) + (paper.finalisedBy ? ' by ' + paper.finalisedBy : '') + '. This paper can no longer be changed.'
        : (isAdmin() ? 'You can edit this draft.' : 'Read only: only an Admin can edit.')));
    for (const id of ['rp-save', 'rp-final', 'rp-refresh', 'rp-del', 'rp-suggest', 'rp-draftall', 'rp-q-std']) $(id).hidden = !edit;
    $('rp-dup').hidden = !isAdmin();
    ['rp-crit-new', 'rp-crit-add', 'rp-seat-new', 'rp-seat-add', 'rp-sc-new', 'rp-sc-add', 'rp-search', 'rp-shortlist', 'rp-q-new', 'rp-q-add', 'rp-q-group'].forEach(id => { $(id).disabled = !edit; });
    renderCriteria(); renderSeats(); afterCandidates(); renderScenarios(); renderQuestions(); renderReview();
  }

  function renderCriteria() {
    const edit = canEdit();
    $('rp-criteria').replaceChildren(...paper.criteria.map(c => h('span', {class: 'rp-chip'},
      h('input', {value: c.label, maxlength: 80, disabled: !edit, 'aria-label': 'Criterion name', onchange: e => { c.label = e.target.value.trim() || c.label; e.target.value = c.label; touch(); renderMatrix(); }}),
      edit ? h('button', {type: 'button', title: 'Remove', 'aria-label': 'Remove ' + c.label, onclick: () => { C.removeCriterion(paper, c.id); touch(); renderCriteria(); renderMatrix(); }, text: '×'}) : null)));
  }
  $('rp-crit-add').addEventListener('click', () => {
    try { C.addCriterion(paper, $('rp-crit-new').value); $('rp-crit-new').value = ''; touch(); renderCriteria(); renderMatrix(); notice(''); } catch (e) { notice(e.message, 'error'); }
  });

  function select(options, value, disabled, onchange, label) {
    return h('select', {disabled, 'aria-label': label, onchange: e => onchange(e.target.value)}, h('option', {value: '', text: '—'}),
      ...options.map(([v, t]) => h('option', {value: v, text: t, selected: v === value})));
  }
  function factsBlock(c) {
    return h('details', {class: 'rp-facts'}, h('summary', {text: 'Evidence from the profile'}),
      h('ul', {}, C.factLines(c.facts).map(l => h('li', {}, l.includes(C.TO_CONFIRM) ? [document.createTextNode(l.replace(C.TO_CONFIRM, '')), h('span', {class: 'rp-unk', text: C.TO_CONFIRM})] : document.createTextNode(l)))));
  }
  const POOLS = ['Existing', 'Additional', 'Civil service / sector'];
  function renderMatrix() {
    const edit = canEdit();
    $('rp-cand-count').textContent = paper.candidates.length || '';
    $('rp-mhead').replaceChildren(h('tr', {}, h('th', {text: 'Candidate'}), h('th', {text: 'Age'}), h('th', {text: 'Pool'}), ...paper.criteria.map(c => h('th', {text: c.label})), h('th', {text: 'Overall'}), ...paper.seats.map(s => h('th', {text: s.label + ' fit'})), h('th', {text: 'Tier'}), h('th', {})));
    $('rp-mbody').replaceChildren(...(paper.candidates.length ? paper.candidates.map(c => h('tr', {},
      h('td', {}, h('span', {class: 'rp-name'}, h('a', {href: 'profile.html?id=' + encodeURIComponent(c.slug || c.id), text: [c.honorifics, c.name].filter(Boolean).join(' ')})), factsBlock(c)),
      h('td', {text: c.facts && c.facts.age ? (c.facts.ageBasis === 'estimate' ? '~' : '') + c.facts.age : C.TO_CONFIRM}),
      h('td', {}, h('input', {value: c.pool, list: 'rp-pools', maxlength: 80, disabled: !edit, 'aria-label': 'Pool for ' + c.name, oninput: e => { c.pool = e.target.value; touch(); }})),
      ...paper.criteria.map(k => h('td', {}, select(C.RATINGS.map(r => [r, r]), c.ratings[k.id] || '', !edit, v => { if (v) c.ratings[k.id] = v; else delete c.ratings[k.id]; touch(); }, k.label + ' for ' + c.name))),
      h('td', {}, select(C.OVERALL.map(o => [o, o]), c.overall, !edit, v => { c.overall = v; touch(); renderProfiles(); }, 'Overall suitability for ' + c.name)),
      ...paper.seats.map(s => h('td', {}, select(C.OVERALL.map(o => [o, o]), c.fits[s.id] || '', !edit, v => { if (v) c.fits[s.id] = v; else delete c.fits[s.id]; touch(); }, 'Fit for ' + s.label + ': ' + c.name))),
      h('td', {}, select(C.TIERS.map(t => [t.key, t.label.split(' — ')[0]]), c.tier, !edit, v => { c.tier = v; touch(); renderTiers(); }, 'Tier for ' + c.name)),
      h('td', {}, edit ? h('button', {type: 'button', class: 'users-button', onclick: () => { C.removeCandidate(paper, c.id); touch(); afterCandidates(); }, text: 'Remove'}) : null)))
      : [h('tr', {}, h('td', {colspan: paper.criteria.length + paper.seats.length + 6, text: 'No candidates yet. Search for a profile above.'}))]));
    if (!$('rp-pools')) document.body.append(h('datalist', {id: 'rp-pools'}, ...POOLS.map(p => h('option', {value: p}))));
  }

  function block(label, value, disabled, onchange, rows = 3) {
    return h('label', {}, label, h('textarea', {rows, maxlength: 4000, disabled, 'aria-label': label, oninput: e => onchange(e.target.value)}, value));
  }
  function renderProfiles() {
    const edit = canEdit();
    $('rp-profiles').replaceChildren(...(paper.candidates.length ? paper.candidates.map((c, i) => h('div', {class: 'rp-prof'},
      h('div', {class: 'rp-prof-head'}, h('b', {text: (i + 1) + '.  ' + [c.honorifics, c.name].filter(Boolean).join(' ')}),
        h('span', {text: 'Age: ' + (c.facts && c.facts.age ? (c.facts.ageBasis === 'estimate' ? '~' : '') + c.facts.age : C.TO_CONFIRM)}), h('span', {text: c.overall || 'Overall not set'}),
        edit ? h('button', {type: 'button', class: 'users-button', onclick: () => { const n = C.fillBlocks(c); if (n) { touch(); renderProfiles(); } notice(n ? n + ' block' + (n === 1 ? '' : 's') + ' filled from the profile for ' + c.name + '.' : 'Nothing to fill: those blocks already have text.'); }, text: 'Fill empty blocks from profile'}) : null),
      h('div', {class: 'rp-prof-body'},
        block('Current positions', c.positions, !edit, v => { c.positions = v; touch(); }, 2),
        block('Career background', c.background, !edit, v => { c.background = v; touch(); }, 4),
        block('Education', c.education, !edit, v => { c.education = v; touch(); }, 2),
        block('Strengths for ' + (paper.role || 'the role'), c.strengths, !edit, v => { c.strengths = v; touch(); }, 3),
        block('Considerations / watch points', c.watch, !edit, v => { c.watch = v; touch(); }, 3))))
      : [h('p', {class: 'users-note', text: 'Add candidates above to write their profiles.'})]));
  }
  function renderTiers() {
    const edit = canEdit();
    $('rp-tiers').replaceChildren(...C.tiers(paper).map(t => h('div', {class: 'rp-tier'}, h('b', {text: t.label}),
      t.key === 'x' ? null : h('textarea', {rows: 3, maxlength: 3000, disabled: !edit, placeholder: 'Overview for this tier: why these candidates, and what to watch', 'aria-label': t.label + ' overview',
        oninput: e => { paper.tierNotes[t.key] = e.target.value; touch(); }}, t.note),
      t.candidates.length ? t.candidates.map(c => h('div', {class: 'rp-who-row'}, h('b', {text: [c.honorifics, c.name].filter(Boolean).join(' ')}),
        h('textarea', {rows: 2, maxlength: 2000, disabled: !edit, placeholder: t.key === '3' ? 'Condition / rationale' : 'Rationale', 'aria-label': 'Rationale for ' + c.name,
          oninput: e => { c.note = e.target.value; touch(); }}, c.note))) : h('p', {class: 'rp-who', text: 'No candidates placed here.'}))));
  }
  function renderQuestions() {
    const edit = canEdit();
    $('rp-q-groups').replaceChildren(...[...new Set(paper.questions.map(q => q.group).filter(Boolean).concat(['On the appointment', 'On the scenarios']))].map(g => h('option', {value: g})));
    $('rp-questions').replaceChildren(...paper.questions.map((q, i) => h('li', {},
      h('input', {value: q.group, maxlength: 120, list: 'rp-q-groups', placeholder: 'Group', disabled: !edit, 'aria-label': 'Group for question ' + (i + 1), style: 'flex:0 1 190px', oninput: e => { q.group = e.target.value; touch(); }}),
      h('input', {value: q.text, maxlength: 600, disabled: !edit, 'aria-label': 'Question ' + (i + 1), oninput: e => { q.text = e.target.value; touch(); }}),
      edit ? h('button', {type: 'button', class: 'users-button', onclick: () => { paper.questions.splice(i, 1); touch(); renderQuestions(); }, text: 'Remove'}) : null)));
  }
  $('rp-q-std').addEventListener('click', () => {
    let n = 0;
    for (const q of C.STANDARD_QUESTIONS) if (!paper.questions.some(x => x.text === q.text)) { paper.questions.push({...q}); n++; }
    if (n) { touch(); renderQuestions(); }
    notice(n ? n + ' standard question' + (n === 1 ? '' : 's') + ' added. Edit or remove any of them.' : 'The standard questions are already in the paper.');
  });
  $('rp-q-add').addEventListener('click', () => {
    const v = $('rp-q-new').value.trim(); if (!v) return;
    paper.questions.push({group: $('rp-q-group').value.trim(), text: v}); $('rp-q-new').value = ''; touch(); renderQuestions();
  });


  // other seats and scenarios
  function afterCandidates() { renderMatrix(); renderProfiles(); renderTiers(); renderScenarios(); }
  function renderSeats() {
    const edit = canEdit();
    $('rp-seats').replaceChildren(...(paper.seats.length ? paper.seats.map(s => h('span', {class: 'rp-chip'},
      h('input', {value: s.label, maxlength: 120, disabled: !edit, 'aria-label': 'Seat name', onchange: e => { s.label = e.target.value.trim() || s.label; e.target.value = s.label; touch(); renderMatrix(); renderScenarios(); }}),
      edit ? h('button', {type: 'button', title: 'Remove', 'aria-label': 'Remove ' + s.label, onclick: () => { C.removeSeat(paper, s.id); touch(); renderSeats(); renderMatrix(); renderScenarios(); }, text: '×'}) : null))
      : [h('span', {class: 'users-note', text: 'No other seats.'})]));
  }
  $('rp-seat-add').addEventListener('click', () => {
    try { C.addSeat(paper, $('rp-seat-new').value); $('rp-seat-new').value = ''; touch(); renderSeats(); renderMatrix(); renderScenarios(); notice(''); } catch (e) { notice(e.message, 'error'); }
  });

  function field(tag, value, props, onchange) { return h(tag, {...props, ...(tag === 'textarea' ? {} : {value}), oninput: e => onchange(e.target.value)}, tag === 'textarea' ? value : null); }
  function scenarioCard(sc, edit) {
    const taken = new Set(sc.replacements.map(r => r.candidateId));
    const byId = id => paper.candidates.find(c => c.id === id);
    const seatSel = h('select', {disabled: !edit, 'aria-label': 'Seat this scenario fills', onchange: e => { sc.seatId = e.target.value; touch(); renderScenarios(); }},
      h('option', {value: '', text: 'Seat: none'}), ...paper.seats.map(s => h('option', {value: s.id, text: 'Seat: ' + s.label, selected: s.id === sc.seatId})));
    const addSel = h('select', {disabled: !edit, 'aria-label': 'Add a replacement candidate', onchange: e => {
      const v = e.target.value; e.target.value = ''; if (!v) return;
      try { C.addReplacement(paper, sc, v); touch(); renderScenarios(); } catch (err) { notice(err.message, 'error'); } }},
      h('option', {value: '', text: 'Add a replacement candidate…'}), ...paper.candidates.filter(c => !taken.has(c.id)).map(c => h('option', {value: c.id, text: c.name})));
    return h('div', {class: 'rp-prof'},
      h('div', {class: 'rp-prof-head rp-sc-head'}, field('input', sc.title, {maxlength: 200, disabled: !edit, 'aria-label': 'Scenario title'}, v => { sc.title = v; touch(); }), seatSel,
        edit ? h('button', {type: 'button', class: 'users-button users-danger', onclick: () => { if (!confirm('Remove this scenario?')) return; C.removeScenario(paper, sc.id); touch(); renderScenarios(); }, text: 'Remove scenario'}) : null),
      h('div', {class: 'rp-prof-body'},
        h('label', {}, 'Introduction', field('textarea', sc.intro, {rows: 3, maxlength: 3000, disabled: !edit, 'aria-label': 'Scenario introduction'}, v => { sc.intro = v; touch(); })),
        h('div', {class: 'rp-sc-h', text: 'Replacement candidates' + (sc.seatId ? ' for ' + ((paper.seats.find(s => s.id === sc.seatId) || {}).label || '') : '')}),
        ...sc.replacements.map(r => h('div', {class: 'rp-repl'}, h('b', {text: (byId(r.candidateId) || {}).name || ''}),
          select(C.OVERALL.map(o => [o, o]), r.fit, !edit, v => { r.fit = v; touch(); }, 'Fit of ' + ((byId(r.candidateId) || {}).name || '')),
          field('textarea', r.rationale, {rows: 2, maxlength: 2000, disabled: !edit, placeholder: 'Rationale', 'aria-label': 'Rationale for ' + ((byId(r.candidateId) || {}).name || '')}, v => { r.rationale = v; touch(); }),
          edit ? h('button', {type: 'button', class: 'users-button', onclick: () => { C.removeReplacement(sc, r.candidateId); touch(); renderScenarios(); }, text: 'Remove'}) : h('span'))),
        edit ? addSel : null,
        h('div', {class: 'rp-sc-h', text: 'Recommended domino sequence'}),
        ...sc.domino.map((r, i) => h('div', {class: 'rp-domino'},
          field('input', r.seat, {maxlength: 160, disabled: !edit, placeholder: 'Seat', 'aria-label': 'Seat in move ' + (i + 1)}, v => { r.seat = v; touch(); }),
          field('input', r.outgoing, {maxlength: 200, disabled: !edit, list: 'rp-cand-names', placeholder: 'Outgoing', 'aria-label': 'Outgoing in move ' + (i + 1)}, v => { r.outgoing = v; touch(); }),
          field('input', r.successor, {maxlength: 200, disabled: !edit, list: 'rp-cand-names', placeholder: 'Successor', 'aria-label': 'Successor in move ' + (i + 1)}, v => { r.successor = v; touch(); }),
          field('textarea', r.rationale, {rows: 2, maxlength: 1500, disabled: !edit, placeholder: 'Rationale', 'aria-label': 'Rationale for move ' + (i + 1)}, v => { r.rationale = v; touch(); }),
          edit ? h('button', {type: 'button', class: 'users-button', onclick: () => { sc.domino.splice(i, 1); touch(); renderScenarios(); }, text: 'Remove'}) : h('span'))),
        edit ? h('div', {}, h('button', {type: 'button', class: 'users-button', onclick: () => { try { C.addDominoRow(sc); touch(); renderScenarios(); } catch (err) { notice(err.message, 'error'); } }, text: 'Add a move'})) : null,
        h('div', {class: 'rp-sc-h', text: 'Note'}),
        field('input', sc.noteTitle, {maxlength: 200, disabled: !edit, placeholder: 'Note title, e.g. Why this candidate', 'aria-label': 'Note title'}, v => { sc.noteTitle = v; touch(); }),
        field('textarea', sc.note, {rows: 3, maxlength: 4000, disabled: !edit, placeholder: 'Shown as a boxed note under this scenario', 'aria-label': 'Scenario note'}, v => { sc.note = v; touch(); })));
  }
  function renderScenarios() {
    const edit = canEdit();
    $('rp-cand-names').replaceChildren(...paper.candidates.map(c => h('option', {value: c.name})));
    $('rp-scenarios').replaceChildren(...(paper.scenarios.length ? paper.scenarios.map(sc => scenarioCard(sc, edit)) : [h('p', {class: 'users-note', text: 'No scenarios.'})]));
  }
  $('rp-sc-add').addEventListener('click', () => {
    try { C.addScenario(paper, $('rp-sc-new').value); $('rp-sc-new').value = ''; touch(); renderScenarios(); notice(''); } catch (e) { notice(e.message, 'error'); }
  });

  function renderReview() {
    const r = C.review(paper);
    $('rp-review').replaceChildren(h('h2', {text: 'Before you finalise'}),
      r.ready ? h('p', {class: 'rp-ok', text: 'Ready to finalise.'}) : h('ul', {class: 'rp-problems'}, r.problems.map(p => h('li', {text: p}))),
      r.warnings.length ? h('ul', {class: 'rp-warnings'}, r.warnings.map(w => h('li', {text: w}))) : null,
      h('p', {class: 'users-note', text: 'Facts come from each profile and show [TO CONFIRM] when the profile does not have them. Ratings, tiers and the recommendation are your judgement.'}));
    $('rp-final').disabled = !r.ready;
  }

  // candidates
  async function resolve(person) {
    for (let i = 0; i < 2 && person && person.merged_into; i++) {
      const m = person.merged_into;
      const d = await api('people/records?perPage=1&fields=' + PEOPLE_FIELDS + '&filter=' + encodeURIComponent('(id="' + q(m) + '" || slug="' + q(m) + '")'));
      if (!d || !d.items[0]) break; person = d.items[0];
    }
    return person;
  }
  async function addPerson(p) {
    try {
      p = await resolve(p);
      if (C.addCandidate(paper, C.candidateFrom(p, globalThis.talentAge, today()))) { touch(); afterCandidates(); notice(''); }
      else notice('That person is already in the paper.');
    } catch (e) { notice(e.message, 'error'); }
  }
  let timer = 0;
  $('rp-search').addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const term = $('rp-search').value.trim(), box = $('rp-results');
      if (term.length < 2) { box.hidden = true; return; }
      try {
        const d = await api('people/records?perPage=8&sort=full_name&fields=' + PEOPLE_FIELDS + '&filter=' + encodeURIComponent('(full_name~"' + q(term) + '" && merged_into="")'));
        if (!d) return;
        box.replaceChildren(...(d.items.length ? d.items.map(p => h('li', {tabindex: 0, onclick: () => { box.hidden = true; $('rp-search').value = ''; addPerson(p); },
          onkeydown: e => { if (e.key === 'Enter') e.target.click(); }}, [p.honorifics, p.full_name].filter(Boolean).join(' '),
          h('small', {text: [p.current_primary_role, p.current_primary_org].filter(Boolean).join(', ') || 'No current role on file'}))) : [h('li', {text: 'No matches'})]));
        box.hidden = false;
      } catch (e) { notice(e.message, 'error'); }
    }, 250);
  });
  function readShortlists() { try { return (JSON.parse(localStorage.getItem('talent_shortlists')) || {}).shortlists || {}; } catch { return {}; } }
  $('rp-shortlist').addEventListener('change', async e => {
    const name = e.target.value; e.target.value = ''; if (!name) return;
    const members = (readShortlists()[name] || {}).members || [];
    let added = 0;
    for (const slug of members.slice(0, 20)) {
      try {
        const d = await api('people/records?perPage=1&fields=' + PEOPLE_FIELDS + '&filter=' + encodeURIComponent('slug="' + q(slug) + '"'));
        if (d && d.items[0]) { const p = await resolve(d.items[0]); if (C.addCandidate(paper, C.candidateFrom(p, globalThis.talentAge, today()))) added++; }
      } catch (err) { notice(err.message, 'error'); break; }
    }
    if (added) { touch(); afterCandidates(); }
    notice(added + ' candidate' + (added === 1 ? '' : 's') + ' added from "' + name + '".');
  });
  $('rp-suggest').addEventListener('click', () => {
    const n = C.applySuggestions(paper);
    if (n) { touch(); renderMatrix(); renderTiers(); }
    notice(n ? n + ' value' + (n === 1 ? '' : 's') + ' suggested from your ratings. Check them, and change any you disagree with.' : 'Nothing to suggest: set some ratings first, or the overall and tier are already chosen.');
  });
  $('rp-draftall').addEventListener('click', () => {
    let n = 0;
    for (const c of paper.candidates) n += C.fillBlocks(c);
    if (n) { touch(); renderProfiles(); }
    notice(n ? n + ' block' + (n === 1 ? '' : 's') + ' filled from the profiles. Anything you had written was kept.' : 'Nothing to fill: those blocks already have text.');
  });
  $('rp-refresh').addEventListener('click', async () => {
    let n = 0;
    for (const c of paper.candidates) {
      try { const p = await api('people/records/' + encodeURIComponent(c.id) + '?fields=' + PEOPLE_FIELDS); if (p) { c.facts = C.factsFrom(p, globalThis.talentAge, today()); n++; } } catch { /* leave as captured */ }
    }
    touch(); renderMatrix(); renderProfiles(); notice('Facts refreshed for ' + n + ' of ' + paper.candidates.length + ' candidates.');
  });

  // save, finalise, export
  const fields = () => ({title: paper.title, role: paper.role, organisation: paper.organisation, member_ids: C.memberIds(paper), data: paper});
  async function save(extra = {}) {
    if (saving) return false; saving = true;
    try {
      const r = await api('board_papers/records/' + encodeURIComponent(rec.id), 'PATCH', {...fields(), ...extra});
      if (!r) return false; rec = r; dirty = false; return true;
    } catch (e) { notice(e.status === 404 ? 'This paper can no longer be changed: it is final or has been removed.' : e.message, 'error'); return false; }
    finally { saving = false; }
  }
  $('rp-save').addEventListener('click', async () => { if (await save()) notice('Draft saved.', 'success'); });
  $('rp-final').addEventListener('click', async () => {
    if (!confirm('Finalise this paper? It is kept exactly as it is now and can no longer be edited.')) return;
    try {
      const done = C.finalise(paper, new Date().toISOString(), user().email || '');
      paper = done;
      if (await save({status: 'final', finalised_at: done.finalisedAt})) { notice('Paper finalised.', 'success'); renderAll(); bindMeta(); } else { paper.finalisedAt = ''; paper.finalisedBy = ''; }
    } catch (e) { notice(e.message, 'error'); }
  });
  $('rp-del').addEventListener('click', async () => {
    if (!confirm('Delete this draft? This cannot be undone.')) return;
    try { await api('board_papers/records/' + encodeURIComponent(rec.id), 'DELETE'); dirty = false; location.href = 'reports.html'; }
    catch (e) { notice(e.status === 404 ? 'This paper cannot be deleted: it is final or already gone.' : e.message, 'error'); }
  });
  $('rp-dup').addEventListener('click', async () => {
    try {
      const copy = C.duplicate(paper);
      const r = await api('board_papers/records', 'POST', {title: copy.title, role: copy.role, organisation: copy.organisation, status: 'draft', member_ids: C.memberIds(copy), data: copy, created_by: user().email || ''});
      if (r) open(r.id);
    } catch (e) { notice(e.message, 'error'); }
  });
  $('rp-docx').addEventListener('click', () => {
    PapersDocx.download(globalThis.docx, paper, rec.status).catch(e => notice('The Word file could not be made: ' + e.message, 'error'));
  });
  window.addEventListener('beforeunload', e => { if (dirty) { e.preventDefault(); e.returnValue = ''; } });

  // start
  (async () => {
    if (!pbIsLoggedIn()) { toLogin(); return; }
    window.addEventListener('talent-auth-change', () => { dirty = false; location.reload(); });
    const id = new URLSearchParams(location.search).get('id');
    try { if (id) await showEditor(id); else await showList(); } catch (e) { notice(e.status === 404 ? 'Talent Sourcing is not set up on the server yet.' : e.message, 'error'); }
  })();
})();

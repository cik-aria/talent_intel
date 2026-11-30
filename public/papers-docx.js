/* Word file for a talent sourcing paper. The `docx` library is passed in, so this module has no network or DOM needs of its own
 * apart from the download helper. Layout follows the board papers: scope and summary, candidate matrix with notes,
 * candidate profiles in five blocks, recommendation by tier with a rationale per candidate, questions for the board. */
(function (root, factory) {
  const api = factory(typeof PaperCore !== 'undefined' ? PaperCore : require('./papers-core.js'));
  if (typeof module === 'object' && module.exports) module.exports = api; else root.PapersDocx = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function (C) {
  const NAVY = '123A6B', GREY = '61748A', PALE = 'EAF1F8';

  function monthYear(asOf) {
    const d = /^\d{4}-\d{2}-\d{2}$/.test(asOf || '') ? new Date(asOf + 'T00:00:00Z') : new Date();
    return d.toLocaleDateString('en-GB', {month: 'long', year: 'numeric', timeZone: 'UTC'});
  }
  const fileName = paper => (paper.title || 'talent-sourcing-paper').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 60) || 'talent-sourcing-paper';
  const ageText = c => c.facts && c.facts.age ? (c.facts.ageBasis === 'estimate' ? '~' : '') + c.facts.age : C.TO_CONFIRM;
  const fullName = c => [c.honorifics, c.name].filter(Boolean).join(' ');
  const tierShort = key => (C.TIERS.find(t => t.key === key) || {label: C.TO_CONFIRM}).label.split(' — ')[0];

  function build(d, paper, status) {
    const para = (text, o = {}) => new d.Paragraph({
      spacing: {after: o.after === undefined ? 120 : o.after, before: o.before || 0}, alignment: o.align, heading: o.heading, bullet: o.bullet,
      children: [new d.TextRun({text: String(text), bold: o.bold, size: o.size, color: o.color, italics: o.italics, allCaps: o.caps})]
    });
    const lines = (text, o) => String(text).split(/\n+/).filter(Boolean).map(t => para(t, o));
    const cell = (text, o = {}) => new d.TableCell({
      width: o.width ? {size: o.width, type: d.WidthType.PERCENTAGE} : undefined,
      shading: o.head ? {type: d.ShadingType.CLEAR, color: 'auto', fill: NAVY} : o.pale ? {type: d.ShadingType.CLEAR, color: 'auto', fill: PALE} : undefined,
      columnSpan: o.span,
      margins: {top: 60, bottom: 60, left: 80, right: 80},
      children: String(text).split('\n').map(line => new d.Paragraph({children: [new d.TextRun({text: line, size: 17, bold: o.head || o.bold, color: o.head ? 'FFFFFF' : undefined})]}))
    });
    const table = (head, rows, widths) => new d.Table({
      width: {size: 100, type: d.WidthType.PERCENTAGE},
      rows: [new d.TableRow({tableHeader: true, children: head.map((t, i) => cell(t, {head: true, width: widths && widths[i]}))}),
        ...rows.map(r => new d.TableRow({children: r.map((t, i) => cell(t, {width: widths && widths[i], bold: i === 0 && !!widths}))}))]
    });
    const h1 = text => para(text, {heading: d.HeadingLevel.HEADING_1, bold: true, size: 30, color: NAVY, before: 280, after: 140});
    const h2 = text => para(text, {heading: d.HeadingLevel.HEADING_2, bold: true, size: 24, color: NAVY, before: 200, after: 100});
    const box = (title, body) => new d.Table({width: {size: 100, type: d.WidthType.PERCENTAGE}, rows: [new d.TableRow({children: [cell(title + '\n' + body, {pale: true})]})]});

    const tiers = C.tiers(paper);
    const names = list => list.length ? list.map(c => c.name).join('; ') : 'None';
    const hasPool = paper.candidates.some(c => c.pool);
    const blank = v => v || C.TO_CONFIRM;

    const matrix = table(['#', 'Candidate', 'Age', ...(hasPool ? ['Pool'] : []), ...paper.criteria.map(c => c.label), 'Overall', ...paper.seats.map(s => s.label + ' fit'), 'Tier'],
      paper.candidates.map((c, i) => [String(i + 1), fullName(c), ageText(c), ...(hasPool ? [c.pool || '–'] : []),
        ...paper.criteria.map(k => c.ratings[k.id] || C.TO_CONFIRM), c.overall || C.TO_CONFIRM, ...paper.seats.map(s => c.fits[s.id] || '–'), tierShort(c.tier)]));

    const profileBlock = (c, i) => [
      new d.Table({width: {size: 100, type: d.WidthType.PERCENTAGE}, rows: [new d.TableRow({children: [
        cell((i + 1) + '.  ' + fullName(c), {head: true, width: 60}), cell('Age: ' + ageText(c), {head: true, width: 20}), cell(c.overall || C.TO_CONFIRM, {head: true, width: 20})]})]}),
      new d.Table({width: {size: 100, type: d.WidthType.PERCENTAGE}, rows: [
        ['Current positions', blank(c.positions)], ['Career background', blank(c.background)], ['Education', blank(c.education)],
        ['Strengths for ' + (paper.role || 'the role'), blank(c.strengths)], ['Considerations / watch points', blank(c.watch)]
      ].map(([k, v]) => new d.TableRow({children: [cell(k, {pale: true, bold: true, width: 25}), cell(v, {width: 75})]}))}),
      para('', {after: 160})
    ].filter(Boolean);

    const seatName = id => (paper.seats.find(s => s.id === id) || {}).label;
    const candById = id => paper.candidates.find(c => c.id === id);
    const scenarioBlocks = paper.scenarios.flatMap(s => [
      h2(s.title),
      ...(s.intro ? lines(s.intro) : []),
      ...(s.replacements.length ? [
        para((seatName(s.seatId) ? seatName(s.seatId) + ' replacement candidates' : 'Replacement candidates'), {bold: true, before: 80}),
        table(['Candidate', (seatName(s.seatId) || 'Seat') + ' fit', 'Rationale'],
          s.replacements.map(r => [fullName(candById(r.candidateId) || {name: C.TO_CONFIRM}), r.fit || C.TO_CONFIRM, blank(r.rationale)]), [30, 15, 55])] : []),
      ...(s.domino.length ? [
        para('Recommended domino sequence', {bold: true, before: 160}),
        table(['Seat', 'Outgoing', 'Successor', 'Rationale'], s.domino.map(r => [blank(r.seat), blank(r.outgoing), blank(r.successor), blank(r.rationale)]), [22, 22, 22, 34])] : []),
      ...(s.note ? [para('', {after: 80}), box(s.noteTitle || 'Note', s.note)] : [])
    ]);
    const qSection = paper.scenarios.length ? 6 : 5;

    const groups = [];
    for (const q of paper.questions) { let g = groups.find(x => x.name === q.group); if (!g) groups.push(g = {name: q.group, items: []}); g.items.push(q.text); }
    let qn = 0;

    const children = [
      para((paper.organisation || '').toUpperCase(), {bold: true, size: 20, color: GREY, after: 60}),
      para(paper.title || C.TO_CONFIRM, {bold: true, size: 44, color: NAVY, after: 80}),
      para('Confidential Paper  |  ' + monthYear(paper.asOf) + '  |  ' + (status === 'final' ? 'Final' : 'DRAFT'), {size: 20, color: GREY, after: 240}),

      h1('1.  Scope & Purpose'),
      ...(paper.scope ? lines(paper.scope) : [para(C.TO_CONFIRM, {italics: true})]),
      table(['Dimension', 'Summary finding'], [
        ['Role', paper.role || C.TO_CONFIRM],
        ['Total candidates profiled', String(paper.candidates.length)],
        ...tiers.filter(t => t.key !== 'x').map(t => [t.label.split(' — ')[0], names(t.candidates)]),
        ...(tiers[3].candidates.length ? [['Not recommended', names(tiers[3].candidates)]] : []),
        ...paper.scenarios.map((s, i) => ['Scenario ' + String.fromCharCode(65 + i), s.title]),
        ...(paper.specialNote ? [['Special note', paper.specialNote]] : [])
      ], [30, 70]),

      h1('2.  Candidate Matrix'),
      para('Facts are taken from each candidate\'s profile. Ratings are the assessor\'s judgement.', {italics: true, color: GREY}),
      matrix,
      ...(paper.matrixNote ? [para('Notes on matrix: ' + paper.matrixNote, {italics: true, color: GREY, before: 100})] : []),

      h1('3.  Detailed Candidate Profiles'),
      ...paper.candidates.flatMap(profileBlock),

      h1('4.  Recommendation'),
      ...tiers.flatMap(t => t.candidates.length || t.note ? [
        h2(t.label), ...(t.note ? lines(t.note) : []),
        ...(t.candidates.length ? [table(['Candidate', t.key === '3' ? 'Condition / rationale' : 'Rationale'], t.candidates.map(c => [fullName(c), blank(c.note)]), [30, 70])] : [])] : []),
      ...(paper.specialNote ? [para('', {after: 80}), box('Special note', paper.specialNote)] : []),

      ...(paper.scenarios.length ? [h1('5.  Scenarios'), ...scenarioBlocks] : []),

      h1(qSection + '.  Key Questions for Board Discussion'),
      ...(groups.length ? groups.flatMap(g => [...(g.name ? [h2(g.name)] : []), ...g.items.map(t => para((++qn) + '.  ' + t))]) : [para(C.TO_CONFIRM, {italics: true})])
    ];

    return new d.Document({
      creator: 'Talent Intel', title: paper.title || 'Talent sourcing paper',
      sections: [{
        properties: {page: {margin: {top: 1000, bottom: 1000, left: 900, right: 900}}},
        headers: {default: new d.Header({children: [para(status === 'final' ? '' : 'DRAFT — not for circulation', {bold: true, size: 16, color: 'B45309', align: d.AlignmentType.RIGHT})]})},
        footers: {default: new d.Footer({children: [new d.Paragraph({alignment: d.AlignmentType.CENTER, children: [
          new d.TextRun({text: 'Confidential  |  Page ', size: 16, color: GREY}), new d.TextRun({children: [d.PageNumber.CURRENT], size: 16, color: GREY})]})]})},
        children
      }]
    });
  }

  async function download(d, paper, status) {
    if (!d || !d.Packer) throw new Error('the Word library did not load. Check your connection and reload.');
    const blob = await d.Packer.toBlob(build(d, paper, status));
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob); a.download = fileName(paper) + (status === 'final' ? '' : '-draft') + '.docx';
    document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  }

  return {build, download, fileName, monthYear};
});

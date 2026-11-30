const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Run the actual navigation renderer, stopping before the rest of the profile.
const html = fs.readFileSync(path.join(__dirname, '../public/profile.html'), 'utf8');
const start = html.indexOf('    function render(p) {');
const end = html.indexOf('      const upd = talentLatestUpdated(p);', start);
const escapeStart = html.indexOf('    function esc(');
const escapeEnd = html.indexOf('    function availTagClass', escapeStart);
const source = html.slice(escapeStart, escapeEnd) + '\n' + html.slice(start, end) + '\n}';

for (const quality of ['high', '', '<img src=x onerror="&#97;&#108;&#101;&#114;&#116;(1)">']) {
  test(`data quality is rendered as text: ${quality || 'empty'}`, () => {
    const element = {};
    const context = {document: {getElementById: () => element}, dqColor: () => '#16a34a'};
    vm.createContext(context);
    vm.runInContext(source, context);
    context.render({data_quality: quality, extraction_confidence: 0.8});
    assert.equal((element.innerHTML.match(/<span/g) || []).length, 2);
    assert.doesNotMatch(element.innerHTML, /<img/i);
    if (quality.startsWith('<')) assert.match(element.innerHTML, /&lt;IMG/);
    else assert.ok(element.innerHTML.includes((quality || 'Not rated').toUpperCase()));
  });
}

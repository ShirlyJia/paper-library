import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { filterPapers, readState, stateSearch, sixMonthsAgo, highlightParts, searchTerms, safeURL, toCSV, scopePath, paperPath, normalizeScope, belongsTo } from '../library.js';
const catalogue = JSON.parse(await readFile(new URL('../data/papers.json', import.meta.url), 'utf8'));
const { papers, categories } = catalogue;
const options = { categories, now: new Date('2026-10-12T12:00:00Z') };

test('search combines English model names and Chinese concepts', () => {
  const fixtures = [
    { id: 'both', title: 'TabPFN Adaptation', summary: '研究表格模型的微调方法。' },
    { id: 'english-only', title: 'TabPFN Inference', summary: '研究推理效率。' },
    { id: 'chinese-only', title: 'Other Model', summary: '研究微调方法。' },
  ];
  const result = filterPapers(fixtures, { ...readState(), query: 'tabpfn 微调' }, options);
  assert.deepEqual(result.map(p => p.id), ['both']);
});
test('search finds model aliases absent from the paper title within the requested scope', () => {
  for (const query of ['LimiX2M', 'LimiX 2M', 'RaBEL']) {
    const matches = filterPapers(papers, { ...readState(), query }, options);
    assert.ok(matches.some(p => p.id === 'arxiv-2606.04485'));
  }
  const retro = filterPapers(papers, { ...readState(), query:'Retro' }, options);
  assert.ok(retro.some(p => p.id === 'arxiv-2610.10317'));
  const scoped = filterPapers(papers, { ...readState(), category:1, section:'industry-models', topic:'tabular-releases', period:'2026', query:'TAFFY' }, options);
  assert.deepEqual(scoped.map(p=>p.id),['arxiv-2610.07559']);
});
test('recent filter uses first publication, not revisions or a year-only date', () => {
  const fixtures = [
    { id: 'recent', title: 'Recent', date: '2026-04-12', updated: '2026-04-12' },
    { id: 'revised', title: 'Revised', date: '2026-04-11', updated: '2026-10-12' },
    { id: 'year-only', title: 'Year only', date: '2026', updated: '2026' },
    { id: 'future', title: 'Future', date: '2026-10-13', updated: '2026-10-13' },
  ];
  const result = filterPapers(fixtures, { ...readState(), period: '6m' }, options);
  assert.deepEqual(result.map(p => p.id), ['recent']);
  assert.equal(sixMonthsAgo(new Date('2026-08-31T00:00:00Z')), '2026-02-28');
});
test('recent filter uses Beijing dates around UTC midnight', () => {
  const now = new Date('2026-10-15T01:00:00+08:00');
  const paper = { id: 'today', title: 'Today', date: '2026-10-15', updated: '2026-10-15' };
  assert.deepEqual(filterPapers([paper], { ...readState(), period: '6m' }, { now }).map(p => p.id), ['today']);
  assert.equal(sixMonthsAgo(now), '2026-04-15');
});
test('static assets share one cache version', async () => {
  const sources = await Promise.all(['../index.html', '../app.js'].map(f => readFile(new URL(f, import.meta.url), 'utf8')));
  const versions = new Set(sources.join('').match(/\?v=\d+/g));
  assert.equal(versions.size, 1, `版本号不一致: ${[...versions]}`);
});
test('search ranks title hits first and ignores version spelling', () => {
  const fixtures = [
    { id: 'mention', title: 'Newer study', summary: 'Compares against TabPFN v2.', date: '2026-09-01', updated: '2026-09-01' },
    { id: 'title', title: 'TabPFN v2 report', summary: 'Model report.', date: '2025-01-01', updated: '2025-01-01' },
    { id: 'other', title: 'TabICL', summary: 'Unrelated model with v2 weights.', date: '2026-10-01', updated: '2026-10-01' },
  ];
  const ids = q => filterPapers(fixtures, readState(`?q=${encodeURIComponent(q)}`)).map(p => p.id);
  assert.deepEqual(ids('TabPFN'), ['title', 'mention']);
  for (const q of ['tabpfn v2', 'TabPFNv2', 'TabPFN-v2']) assert.deepEqual(ids(q), ['title', 'mention'], q);
  assert.deepEqual(searchTerms('TabPFN 2'), ['tabpfn']);
  assert.deepEqual(ids('2025'), ['title']);
  assert.deepEqual(filterPapers(fixtures, readState('?q=TabPFN&sort=newest')).map(p => p.id), ['mention', 'title']);
});
test('relevance is the default sort only while searching', () => {
  assert.equal(readState('?q=TabPFN').sort, 'relevance');
  assert.equal(readState('?sort=relevance').sort, 'newest');
  assert.equal(stateSearch(readState('?q=TabPFN')), 'q=TabPFN');
  assert.equal(stateSearch(readState('?q=TabPFN&sort=newest')), 'q=TabPFN&sort=newest');
});
test('highlight marks every term case-insensitively, longest first', () => {
  assert.deepEqual(highlightParts('TabPFN and tabpfn-2.5 (TabPFN)', ['tabpfn', 'tabpfn-2.5']),
    [{ text: 'TabPFN', hit: true }, { text: ' and ', hit: false }, { text: 'tabpfn-2.5', hit: true }, { text: ' (', hit: false }, { text: 'TabPFN', hit: true }, { text: ')', hit: false }]);
  assert.deepEqual(highlightParts('a.b', ['.']), [{ text: 'a', hit: false }, { text: '.', hit: true }, { text: 'b', hit: false }]);
  assert.deepEqual(highlightParts('plain', []), [{ text: 'plain', hit: false }]);
});
test('category, publication, code and saved filters intersect', () => {
  const saved = new Set(papers.map(p => p.id));
  const result = filterPapers(papers, { ...readState(), category: 4, status: 'published', codeOnly: true, savedOnly: true }, { ...options, saved });
  assert.ok(result.length > 0);
  assert.ok(result.every(p => p.category === 4 && p.status === 'published' && p.code));
  assert.deepEqual(filterPapers(papers, { ...readState(), savedOnly: true }, options), []);
});
test('shareable filters round-trip, invalid input falls back safely', () => {
  const original = { ...readState(), query: '因果 TabPFN', category: 3, section: 'causal-estimation', topic: 'continuous-iv', status: 'published', period: '2026', codeOnly: true, page: 2 };
  assert.deepEqual(readState(stateSearch(original)), original);
  const invalid = readState('?category=NaN&status=anything&sort=no&page=-100');
  assert.equal(invalid.category, 0); assert.equal(invalid.status, 'all'); assert.equal(invalid.page, 1);
});

test('all papers have exactly one complete path and child counts sum to their parent', () => {
  assert.ok(papers.every(p => paperPath(p, categories).length === 3));
  for (const category of categories) {
    const parents = papers.filter(p => belongsTo(p, category));
    assert.equal(category.children.reduce((n, s) => n + papers.filter(p => belongsTo(p, s)).length, 0), parents.length);
    for (const section of category.children) {
      assert.equal(section.children.reduce((n, t) => n + papers.filter(p => belongsTo(p, t)).length, 0), papers.filter(p => belongsTo(p, section)).length);
    }
  }
});

test('topic scope narrows its parent and respects other filters', () => {
  const state = { ...readState(), category: 3, section: 'causal-estimation', topic: 'continuous-iv' };
  const result = filterPapers(papers, state, options);
  const topicPapers = papers.filter(p => p.topicId === state.topic);
  assert.ok(topicPapers.length > 0);
  assert.deepEqual(new Set(result.map(p => p.id)), new Set(topicPapers.map(p => p.id)));
  assert.ok(filterPapers(papers, { ...state, codeOnly: true }, options).every(p => p.code));
  const path = scopePath(categories, state);
  assert.deepEqual(path.map(n => n.name), ['因果分析与决策', '因果效应与干预评估', '连续处理与工具变量']);
  assert.ok(toCSV(result, categories).includes('因果效应与干预评估'));
});

test('invalid child links fall back to the nearest valid ancestor', () => {
  const state = { ...readState(), category: 3, section: 'causal-estimation', topic: 'schema-matching', query: '因果' };
  const fixed = normalizeScope(state, categories);
  assert.equal(fixed.topic, ''); assert.equal(fixed.section, 'causal-estimation'); assert.equal(fixed.query, '因果');
  const wrongBranch = normalizeScope({ ...state, section: 'industry-models' }, categories);
  assert.equal(wrongBranch.category, 3); assert.equal(wrongBranch.section, ''); assert.equal(wrongBranch.topic, '');
});

test('category names match the approved directory labels', () => {
  const names = [
    '模型进展、应用与评测', '表格预测与决策', '因果分析与决策',
    '数据结构化与特征构建', '上下文学习与推理', '表格基础模型适配与蒸馏',
  ];
  assert.deepEqual(categories.map(c => c.name), names);
  assert.deepEqual(categories.map(c => c.fullName), names);
});
test('external links reject executable schemes; CSV preserves quotes and blocks formula execution', () => {
  assert.equal(safeURL('javascript:alert(1)'), null);
  assert.equal(safeURL('https://arxiv.org/abs/2610.12005'), 'https://arxiv.org/abs/2610.12005');
  const text = toCSV([{ ...papers[0], title: '=test,"quoted"' }], categories);
  assert.ok(text.startsWith('\uFEFF')); assert.ok(text.includes('"\'=test,""quoted"""'));
});

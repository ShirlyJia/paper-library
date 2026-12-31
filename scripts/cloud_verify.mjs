import { readFileSync } from 'node:fs';
import { filterPapers } from '../library.js';

const catalog = JSON.parse(readFileSync('data/papers.json', 'utf8'));
const input = JSON.parse(readFileSync(process.argv[2], 'utf8'));
for (const { paper: p } of [...input.included, ...input.corrected]) {
  const state = {category:p.category, section:p.section, topic:p.topicId, status:'all', period:p.date.slice(0,4),
    sort:'added', query:p.aliases?.[0] || p.title};
  const rows = filterPapers(catalog.papers, state, {categories:catalog.categories});
  if (!rows.some(row => row.id === p.id)) throw Error('目录、年份或简称检索未找到 ' + p.id);
}

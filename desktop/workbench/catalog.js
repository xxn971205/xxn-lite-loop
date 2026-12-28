import { bucket, findIssue, includes } from '../prototype/model.js'
export const backlog = new Set(['backlog', 'planned', 'queue'])
export const statusFilter = (key) => (backlog.has(key) ? 'backlog' : key)
export const issueBody = (i) =>
  i.draft
    ? [i.goal?.trim() && '## 目标与范围\n\n' + i.goal, i.accept?.trim() && '## 验收条件\n\n' + i.accept]
        .filter(Boolean)
        .join('\n\n')
    : i.design?.text || i.requestText || ''
export const readingStart = (rows, id) =>
  rows.find((i) => i.issue === id) || rows.find((i) => !!issueBody(i)) || rows[0]
export function inCategory(i, key) {
  switch (key) {
    case 'total':
      return !i.draft
    case 'all':
      return !i.draft && bucket(i) !== 'ended'
    case 'backlog':
      return backlog.has(bucket(i))
    default:
      return key === bucket(i)
  }
}
export function searchBody(i, query) {
  const q = query.trim()
  return q.length >= 2 && !/(^|\s)\S*#\d+(\s|$)/.test(q) && !/^\d+$/.test(q) && includes(issueBody(i), q)
}
export const matchesRequirement = (i, q, tier, read) =>
  (!tier || i.plan?.tier === tier) && (findIssue(i, q) || (read && searchBody(i, q)))
export const outcomes = ['全部', '完成', '暂停', '放弃']
export const outcomeName = (outcome) => (outcome === '暂停' ? '暂停收尾' : outcome)
export const forOutcome = (i, outcome) => outcome === '全部' || i.closed?.result === outcome
export function categoryOptions(items, filter, hasHistory) {
  const fixed = [
    ['all', '未结束'],
    ['active', '推进中'],
    ['backlog', '未开工'],
    ['paused', '已暂停'],
    ['external', '待对账'],
    ['ended', '已结束'],
    ['draft', '本地草稿'],
  ]
  if (hasHistory) fixed.unshift(['total', '全部需求'])
  return fixed.filter(
    ([k]) => !['external', 'draft'].includes(k) || filter === k || items.some((i) => inCategory(i, k))
  )
}

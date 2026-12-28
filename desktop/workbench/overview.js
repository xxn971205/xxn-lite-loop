import { bucket, buckets, unitName, scoped, tag } from '../prototype/model.js'
import { capacity } from './capacity.js'

export function coverage(view, id) {
  if (view.offline.includes(id)) return '离线跳过'
  if (view.uncovered.includes(id)) return '未覆盖'
  if (view.missing.includes(id)) return '未查全'
  return '已查全'
}
export const readiness = {
  ready: '已就绪',
  repo_half_configured: '待补登记',
  repo_unregistered: '未登记',
  machine_cold: '本机待初始化',
}
export function registryRows(view) {
  return view.repos.map((p) => {
    const sources = p.config?.sources || {}
    const access = { denied: '授权不足', slug_collision: '同名跨站冲突' }[p.coverage] || coverage(view, p.id)
    const setup = readiness[p.setup] || '待核实'
    const bound = ['mismatch', 'slug_collision'].includes(p.binding) ? '绑定不符' : p.bound === true ? '已绑定' : p.bound === false ? '未绑定' : '待核实'
    const ready = p.setup === 'ready'
    const issueCount = view.live.filter((i) => i.repo === p.id).length
    const overrides = Object.values(sources).filter((item) => item === '工程').length
    return {
      p,
      access,
      setup,
      bound,
      ready,
      issueCount,
      overrides,
      gap: access !== '已查全' || !ready || p.bound !== true,
    }
  })
}
export function deltaLine({ i, kind, fields, before }) {
  const now = i.closed?.result || bucket(i) === 'ended' ? tag(i)[0] : unitName(i) || buckets[bucket(i)]
  return {
    path: before && before !== now ? before + ' → ' + now : now,
    status: kind === 'seen' ? '本次新见' : kind === 'closed' ? '已结束' : fields?.join('、') || '有变化',
  }
}

// Drill into a whole group even when starting in one member. Only the owner
// counts an issue, while every involved group reserves a main session slot.
export function groupRows(data, view) {
  const limits = capacity(data)
  const selected = new Set(view.repos.map((p) => p.id))
  return limits.rows
    .filter((row) => row.key.startsWith('g:') && row.members.some((id) => selected.has(id)))
    .map((row) => {
      const group = scoped(data, row.key)
      const value = (n) => (row.partial && !n ? null : n)
      return {
        key: row.key,
        label: row.label,
        members: row.members,
        partial: row.partial,
        count: value(group.live.length),
        todo: value(group.todo.length),
        sessions: value(row.jobs.length),
        limit: limits.groupLimit,
      }
    })
}

import { isFollow, later } from '../prototype/model.js'

// Registry-wide limits are personal settings. An absent or disagreeing
// observation is different from the API's explicit null (unlimited).
export function machineLimit(data, key) {
  if (data.observation) return data.observation.limits[key]
  const observed = new Set(
    data.repos.filter((p) => p.config?.ok).map((p) => p.config.effective?.concurrency?.[key])
  )
  return observed.size === 1 ? [...observed][0] : undefined
}
export const limitText = (n) => (n === null ? '不限' : n === undefined ? '未核实' : String(n))

export function capacity(data) {
  const { status, repos, groups } = data
  const gaps = new Set(
    [...status.offline_skipped_repos, ...status.incomplete_repos, ...(data.uncoveredRepos || [])].map((k) =>
      k.toLowerCase()
    )
  )
  const associated = new Map(),
    buckets = new Map()
  const add = (key, label, members) => {
    const row = { key, label, jobs: [], members, partial: members.some((id) => gaps.has(id.toLowerCase())) }
    buckets.set(key, row)
    for (const member of members) {
      const id = member.toLowerCase()
      if (!associated.has(id)) associated.set(id, new Set())
      associated.get(id).add(row)
    }
    return row
  }
  for (const [name, members] of Object.entries(groups)) add('g:' + name, name, members)
  const ensureSolo = (id) => {
    if (!associated.has(id.toLowerCase())) add('r:' + id, id, [id])
    return associated.get(id.toLowerCase())
  }
  for (const p of repos) ensureSolo(p.id)
  if (data.observation) {
    const { main, follow, occupied } = data.observation
    const issues = new Map(status.issues.map(i => [i.issue, i]))
    for (const s of occupied) {
      for (const key of s.buckets) {
        const id = key.slice(2)
        const row = buckets.get(key) || add(key, id, [id])
        row.jobs.push({ i: issues.get(s.issue), s })
      }
    }
    return summary(main, follow)
  }
  const seen = new Set()
  let main = 0,
    follow = 0
  for (const i of status.issues) {
    if (later(i)) continue
    for (const s of i.active_sessions || []) {
      const id = JSON.stringify([i.issue.toLowerCase(), s.unit, s.attempt])
      if (seen.has(id)) continue
      seen.add(id)
      if (isFollow(s)) {
        follow++
        continue
      }
      main++
      const counted = new Set()
      for (const repo of [i.repo, ...(i.repos || [])]) {
        for (const row of ensureSolo(repo)) counted.add(row)
      }
      for (const row of counted) row.jobs.push({ i, s })
    }
  }
  return summary(main, follow)

  function summary(main, follow) {
    const rows = [...buckets.values()]
    for (const row of rows) row.used = data.observation ? data.observation.group_used[row.key] ?? 0 : row.jobs.length
    return {
      main, follow, partial: gaps.size > 0, rows,
      mainLimit: machineLimit(data, 'max_mainline_sessions'),
      groupLimit: machineLimit(data, 'max_group_mainline_sessions'),
      followLimit: machineLimit(data, 'max_follow_sessions'),
    }
  }
}

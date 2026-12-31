function progressFingerprint(i) {
  const rows = (items, keys) => (items || []).map(row => JSON.stringify(keys.map(k => row[k]))).sort()
  const h = i.history || {}
  return {
    生命周期: [i.lifecycle, i.state, i.run, i.closed?.result],
    阶段: [i.current_unit?.id, i.current_unit?.attempt, i.current_unit?.status,
      rows(i.stages, ['id', 'done', 'current', 'attempts', 'redo_cutoff'])],
    计划: [i.plan?.version, i.plan?.tier],
    设计: [i.design?.version, i.design?.hash],
    等待: [rows(i.waiting, ['on', 'unit', 'attempt', 'why']), rows(i.unanswered_asks, ['key', 'pr', 'head'])],
    阻塞: [i.blocked, rows(i.blockers, ['kind'])],
    未停会话: rows(i.active_sessions, ['unit', 'attempt', 'git_state', 'host_state', 'stop_fail']),
    待执行动作: rows(i.pending_actions, ['type', 'key']),
    问题: rows(i.open_problems, ['pid', 'triage', 'state']),
    评审: [h.review_rounds, h.review_blocking_rounds, h.rulings_count],
    合并记录: [rows(h.merged_prs, ['repo', 'pr', 'head', 'base_branch', 'unit_attempt']), h.merge_failures_count],
    跟进: [i.follow, h.follow?.group, h.follow?.active, h.follow?.summaries_count, h.follow?.commitments_count],
  }
}

function snapshot(data) {
  const repos = new Map()
  for (const p of data.repos) {
    if (p.coverage === 'complete') repos.set(p.id, { settings: p.registration, issues: new Map() })
  }
  for (const i of data.status.issues) repos.get(i.repo)?.issues.set(i.issue, progressFingerprint(i))
  return { at: data.capturedAt, repos }
}

function compare(previous, current) {
  const delta = { at: previous.at, compared: [], issues: [], config: [], unseen: {} }
  for (const [repo, { settings, issues }] of current.repos) {
    const prior = previous.repos.get(repo)
    if (!prior) continue
    delta.compared.push(repo)
    const keys = Object.keys(settings).filter(k => settings[k] !== prior.settings[k])
    if (keys.length) delta.config.push({ repo, keys })
    for (const [issue, next] of issues) {
      const before = prior.issues.get(issue)
      if (!before) {
        if (next.生命周期[0] !== '已结束') delta.issues.push({ issue, kind: 'seen' })
        continue
      }
      const fields = Object.keys(next).filter(k => JSON.stringify(before[k]) !== JSON.stringify(next[k]))
      const closed = next.生命周期[0] === '已结束' && before.生命周期[0] !== '已结束'
      if (fields.length) delta.issues.push({ issue, fields, kind: closed ? 'closed' : 'changed', before: before.生命周期[0] })
    }
    for (const [id, item] of prior.issues) {
      if (!issues.has(id) && item.生命周期[0] !== '已结束') delta.unseen[repo] = (delta.unseen[repo] || 0) + 1
    }
  }
  return delta
}

export function workspace() {
  let serial = 0, visible, lastSuccess
  const modes = new Map()
  return async (request, history = false, accept = () => true) => {
    const ticket = ++serial
    let result
    try {
      result = await request()
    } catch {
      result = { state: 'unavailable', reason: '本机连接中断', paths: [] }
    }
    if (serial !== ticket || !result) return null
    const data = result.data
    if (history && visible && (!data || (visible.identity === data.identity &&
        data.repos.some(p => p.coverage !== 'complete' &&
          visible.repos.some(old => old.id === p.id && old.coverage === 'complete'))))) {
      return { state: 'ready', data: visible, message: '历史未查全，仍显示上次读取的资料。请重试。' }
    }
    if (!accept(result)) return null
    if (!data) {
      modes.clear()
      visible = undefined
      return { ...result, lastSuccess }
    }
    if (!data.identity || visible?.identity !== data.identity) {
      modes.clear()
      lastSuccess = undefined
    }
    if (data.identity && data.repos.every(p => p.coverage === 'complete')) {
      lastSuccess = { at: data.capturedAt, count: data.status.issues.length, history: data.status.filter.include_ended }
    }
    if (data.identity) {
      const mode = data.status.filter.include_ended
      const { previous, success = new Map() } = modes.get(mode) || {}
      const current = snapshot(data)
      if (previous) data.changes = compare(previous, current)
      for (const p of data.repos) {
        const row = current.repos.get(p.id)
        if (row) success.set(p.id, { at: current.at, count: row.issues.size })
        else p.lastSuccess = success.get(p.id)
      }
      modes.set(mode, { previous: current, success })
    }
    visible = data
    return result
  }
}

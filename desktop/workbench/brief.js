import {
  bucket,
  buckets,
  tag,
  unitName,
  action,
  attention,
  uniqueRepo,
  completed,
  observationGap,
  overviewNext,
  mainConflict,
} from '../prototype/model.js'

// A local digest, assembled only from the same scoped records visible in the workbench.
export function digest(a, includeQueue = true) {
  const { data, view, scope } = a,
    { repos, offline, missing, uncovered, todo, live, sessions } = view
  const names = (list) => list.map((id) => uniqueRepo(data, id)).join('、')
  const label =
    scope === '*'
      ? '全部工程'
      : scope.startsWith('g:')
      ? '工程组 · ' + scope.slice(2)
      : uniqueRepo(data, scope.slice(2))
  const skipped = new Set([...offline, ...missing, ...uncovered])
  const covered = repos.length - skipped.size
  const out = [
    'Lite Loop · ' +
      label +
      ' · ' +
      (__REPLAY__ ? '示例数据' : new Date(data.capturedAt).toLocaleString('zh-CN') + ' 只读快照'),
  ]
  const issue = (i) => uniqueRepo(data, i.repo) + ' #' + i.number + ' ' + i.title
  const progress = (i) =>
    i.stages?.length ? ' · 已完成 ' + completed(i) + '/' + i.stages.length + ' 阶段' : ''
  const hint = (i) => {
    const next = mainConflict(i) || observationGap(i) ? overviewNext(i) : i.next
    return next ? '\n  下一步 · ' + next : ''
  }
  out.push('完整覆盖 ' + covered + ' / ' + repos.length + ' 个工程，按需求主仓统计。')
  if (offline.length) out.push('离线跳过 · ' + names(offline))
  if (missing.length) out.push('未查全 · ' + names(missing))
  if (uncovered.length) out.push('缺少账号 · ' + names(uncovered))
  if (!covered && !view.issues.length) {
    out.push('当前范围没有可用的需求数据。')
    return out.join('\n')
  }
  const ids = ['active', 'planned', 'queue', 'paused', 'external']
  const group = (k) => live.filter((i) => bucket(i) === k)
  out.push(
    '',
    (skipped.size ? '已查范围内' : '') +
      '未结束 ' +
      live.length +
      ' 项。' +
      ids
        .filter((k) => group(k).length)
        .map((k) => buckets[k] + ' ' + group(k).length)
        .join('，')
  )
  const running = sessions.filter((s) => s.host_state === 'running' && s.git_state === 'running').length
  out.push('当前会话 ' + sessions.length + ' 个，已确认运行 ' + running + ' 个。')
  out.push('', '待我处理 · ' + todo.length)
  if (todo.length)
    todo.forEach((i) => {
      const [label, , , why] = action(i)
      out.push(
        '• ' + issue(i) + ' ｜ ' + label + (why && why !== label ? ' · ' + why : '') + progress(i) + hint(i)
      )
    })
  else out.push(skipped.size ? '已查范围内暂无待办。' : '暂无待办。')
  for (const k of ids) {
    if (!includeQueue && k !== 'active') continue
    const list = group(k).filter((i) => !attention(i))
    if (!list.length) continue
    out.push('', buckets[k] + (list.length === group(k).length ? '' : ' · 已列出的待办除外'))
    for (const i of list) {
      const status = tag(i)[0],
        detail = [
          k === 'active' && i.current_unit?.kind === 'stage' && i.current_unit.id
            ? '阶段 ' + i.current_unit.id
            : null,
          k === 'active' ? unitName(i) : i.plan?.tier,
          k === 'active' && status !== unitName(i) ? status : null,
        ].filter(Boolean)
      out.push(
        '• ' +
          issue(i) +
          (detail.length ? ' ｜ ' + detail.join(' · ') : '') +
          (k === 'active' || k === 'paused' ? progress(i) : '') +
          hint(i)
      )
    }
  }
  return out.join('\n')
}

// Comparisons stay inside the selected primary-repository scope.
export function changesIn(a) {
  const delta = a.data.changes
  if (!delta) return null
  const compared = a.view.repos.filter((p) => delta.compared.includes(p.id))
  const belongs = (repo) => compared.some((p) => p.id === repo)
  const current = new Map(a.view.issues.filter((i) => belongs(i.repo)).map((i) => [i.issue, i]))
  const issues = delta.issues
    .filter((row) => current.has(row.issue))
    .map((row) => ({ ...row, i: current.get(row.issue) }))
  const config = delta.config
    .filter((c) => belongs(c.repo))
    .flatMap((c) => c.keys.map((key) => ({ repo: c.repo, key })))
  const unseen = Object.entries(delta.unseen).filter(([id, n]) => belongs(id) && n > 0)
  return { at: delta.at, compared, issues, config, unseen, size: issues.length + config.length }
}

// 演示记录和本机快照共用范围、分类与检索逻辑。
export const short = (id) => (id || '').split('/').pop()
export const slots = {
  stage: '通用阶段',
  intake: '需求承接',
  planning: '需求规划',
  delivery: '阶段交付',
  verification: '环境验证',
  release: '上线准备',
  fix: '问题修复',
  ruling: '独立裁决',
  follow: '群跟进',
  retro: '复盘',
  scheduler: '调度',
  patrol: '巡检',
  subagent: '子代理',
}
export const presets = {
  直行: ['关', '关', '关', '关', '开', '自动', '自动', '自动', '自动', false, null],
  定型: ['关', '开', '关', '关', '开', '自动', '自动', '停', '自动', false, 2],
  实证: ['开', '开', '开', '关', '开', '自动', '停', '停', '停', true, null],
}
export const confirmNames = ['承接', '需求设计', '确认开工', '合并进基线', '合并主分支'],
  gateNames = ['进入需求规划', '进入阶段交付', '进入环境验证', '进入上线准备']
export const buckets = {
  active: '推进中',
  planned: '已规划',
  queue: '待规划',
  paused: '已暂停',
  external: '外部关闭',
  ended: '已结束',
  draft: '本地草稿',
}
export const tones = {
  active: 'blue',
  planned: 'violet',
  queue: 'teal',
  paused: 'muted',
  external: 'red',
  ended: 'green',
  draft: 'muted',
}
export const later = (i) => i.lifecycle === '已结束'
export const waiting = (i) => i.waiting?.some((w) => w.on === '用户') || false
export function inInbox(i, filter = '全部') {
  if (later(i) || i.draft) return false
  const confirm = waiting(i) || !!i.unanswered_asks?.length
  const blocked = !!i.blocked || i.lifecycle === '被外部关闭'
  return filter === '待确认' ? confirm : filter === '有阻塞' ? blocked : confirm || blocked
}
export const attention = (i) => inInbox(i)
export function bucket(i) {
  if (i.draft) return 'draft'
  if (later(i)) return 'ended'
  if (i.lifecycle === '被外部关闭') return 'external'
  if (i.lifecycle === '未开工/已停') {
    if (i.run === 'off') return 'paused'
    if (i.run == null) return i.plan ? 'planned' : 'queue'
  }
  return 'active'
}
export const titleFor = (i) => short(i.repo) + (i.draft ? ' · 草稿' : ' #' + i.number)
export const includes = (str, q) =>
  String(str ?? '')
    .toLowerCase()
    .includes(q.trim().toLowerCase())
export function findIssue(i, q) {
  const columns = [
    i.issue,
    i.title,
    i.repo,
    i.plan?.tier,
    i.current_unit?.name,
    i.lifecycle === '未开工/已停' ? (bucket(i) === 'paused' ? '已停' : '未开工') : i.lifecycle,
    buckets[bucket(i)],
    tag(i)[0],
    titleFor(i),
  ]
  return String(q ?? '')
    .normalize('NFKC')
    .trim()
    .split(/\s+/)
    .every((term) => {
      const ref = /^([^\s#]*)#([0-9]+)$/.exec(term)
      if (!ref) return columns.some((s) => includes(s, term))
      return (
        !i.draft &&
        String(i.number) === ref[2] &&
        (!ref[1] || [i.repo, short(i.repo)].some((id) => id.toLowerCase() === ref[1].toLowerCase()))
      )
    })
}
export const active = (i) => bucket(i) === 'active'
export const completed = (i) => (i.stages || []).filter((t) => t.done).length
export const unitName = (i) =>
  i.current_unit?.name ||
  i.stages?.find((t) => t.current)?.name ||
  (i.lifecycle === '收尾中' || i.lifecycle === '复盘中' ? i.lifecycle : null)
export const mainStages = (i) => i.stages?.length || 0
export const isFollow = (s) => s.unit === '跟进' || s.session === '跟进'
function currentSessions(i) {
  const unit = i.current_unit
  return (i.active_sessions || []).filter(
    (s) =>
      !isFollow(s) && (!unit || (s.unit === unit.id && (unit.attempt == null || s.attempt === unit.attempt)))
  )
}
export function observationGap(i) {
  if (tag(i)[0] !== '待核实') return null
  return (
    currentSessions(i).find(
      (s) => s.git_state === 'running' && ['unknown', 'missing', 'exited'].includes(s.host_state)
    )?.host_state ?? null
  )
}
export function tag(i) {
  if (i.draft) return ['本地草稿', 'muted', 'edit']
  if (later(i)) {
    if (i.closed?.result === '完成') return ['已完成', 'muted', 'ok']
    if (i.closed?.result === '暂停') return ['暂停收尾', 'muted', 'pause']
    if (i.closed?.result === '放弃') return ['已放弃', 'muted', 'empty']
    return ['已结束', 'muted', 'info']
  }
  if (bucket(i) === 'external') return ['待对账', 'red', 'alert']
  if (i.blocked) return ['有阻塞', 'red', 'stop']
  if (mainConflict(i)) return ['主干冲突', 'red', 'branch']
  if (waiting(i) || i.unanswered_asks?.length) return ['待我确认', 'amber', 'clock']
  if (bucket(i) === 'paused') return ['已暂停', 'muted', 'pause']
  if (bucket(i) === 'planned') return ['待开工', 'violet', 'calendar']
  if (bucket(i) === 'queue') return ['待规划', 'teal', 'dot']
  if (
    i.waiting?.some(
      (w) =>
        w.unit !== '跟进' &&
        w.session !== '跟进' &&
        (!i.current_unit || w.unit === i.current_unit.id) &&
        (w.why === '等名额' || w.why?.startsWith('等名额（'))
    )
  )
    return ['等名额', 'muted', 'clock']
  if (i.lifecycle === '收尾中' || i.lifecycle === '复盘中') return [i.lifecycle, 'violet', 'progress']
  const unit = i.current_unit,
    ss = currentSessions(i)
  if (ss.some((s) => s.stop_fail)) return ['停会失败', 'red', 'stop']
  if (unit?.status === 'ready_to_merge') return ['待合基线', 'violet', 'merge']
  if (ss.some((s) => s.git_state === 'inflight_delivered')) return ['回执在途', 'muted', 'inbox']
  if (unit?.status === 'delivered_unstopped' || ss.some((s) => s.git_state === 'delivered_unstopped'))
    return ['交回待停', 'muted', 'inbox']
  if (ss.some((s) => s.host_state === 'running' && s.git_state === 'running'))
    return ['执行中', 'blue', 'live']
  if (ss.length) return ['待核实', 'amber', 'info']
  if (i.waiting?.some((w) => w.on === '搭档')) return ['等搭档', 'muted', 'clock']
  if (i.waiting?.some((w) => w.on === '巡检')) return ['等巡检', 'amber', 'clock']
  if (unit?.status === 'waiting_confirm') return ['等待确认', 'amber', 'clock']
  if (unit?.status === 'blocked') return ['单元受阻', 'red', 'alert']
  return [i.pending_actions?.length ? '待调度' : '推进中', 'blue', 'progress']
}
export function pendingQuestions(i) {
  return (i.unanswered_asks || [])
    .map((question, index) => ({ question, index }))
    .sort((a, b) => Number(b.question.topic === '主干合并冲突') - Number(a.question.topic === '主干合并冲突'))
}
export const mainConflict = (i) => i.unanswered_asks?.find((q) => q.topic === '主干合并冲突')
export function action(i) {
  const w = i.waiting?.find((w) => w.on === '用户') || i.waiting?.[0],
    q = mainConflict(i) || i.unanswered_asks?.[0]
  if (i.blocked || bucket(i) === 'external')
    return [
      bucket(i) === 'external' ? '核对关单' : '处理阻塞',
      'red',
      'alert',
      i.blockers?.[0]?.summary || '核对平台与本机记录',
    ]
  if (q || waiting(i)) {
    if (q?.topic === '合并进基线') return ['核对基线', 'violet', 'branch', '交付分支合入需求基线']
    if (q?.topic === '主干合并冲突') return ['处理冲突', 'red', 'branch', '选择修复、改计划或收尾']
    const merge = q?.topic === '合并主分支'
    return [
      merge ? '确认合并' : q?.topic === '需求设计' ? '确认设计' : '查看提问',
      merge ? 'violet' : 'blue',
      merge ? 'merge' : 'review',
      q?.topic || w?.why || '等待你的确认',
    ]
  }
  return [tag(i)[0], tag(i)[1], tag(i)[2], w?.why || tag(i)[0]]
}
export function overviewNext(i) {
  if (mainConflict(i)) return '请先处理主干合并冲突，修复后重新核对目标与候选版本。'
  if (i.next) return i.next
  if (i.blocked || attention(i)) return action(i)[3]
  if (bucket(i) === 'planned') return '已记录路线，尚未开工。先核对阶段与验收条件。'
  if (bucket(i) === 'queue') return '尚未记录路线。先补齐目标、范围与测试期望。'
  if (bucket(i) === 'paused') return '当前暂停。恢复前请核对挂起会话与已经落账的回执。'
  if (bucket(i) === 'ended')
    return '收尾结果为' + (i.closed?.result || '未提供') + '。如需确认上线或验收，请核对独立证据。'
  if (i.current_unit?.status === 'ready_to_merge') return '待调度核对检查结果并合进需求基线。'
  const gap = observationGap(i)
  if (gap === 'missing') return 'Loop 记录为运行中，本次快照未见对应会话。可在「运行与巡检」核对。'
  if (gap === 'exited') return '会话已退出，Loop 仍记录为运行中。请核对巡检与回执记录。'
  if (gap === 'unknown') return 'Loop 记录为运行中，本次没有读到会话状态。可在「运行与巡检」核对。'
  const status = tag(i)[0]
  if (status === '执行中') return '采集时已看到当前会话运行。等本轮交回后，核对回执和验证结果。'
  if (status === '交回待停') return '本轮已有回执，仍需确认对应会话已停止。'
  if (status === '回执在途') return '先核对本轮回执是否落账，再决定后续动作。'
  if (status === '停会失败') return '查看会话与巡检记录，核对停会结果。'
  const wait = i.waiting?.find(
    (w) =>
      w.session !== '跟进' &&
      w.unit !== '跟进' &&
      (!w.unit || !i.current_unit || w.unit === i.current_unit.id)
  )
  if (wait) return wait.why || '等待' + wait.on + '处理。'
  if (i.pending_actions?.length) return '还有 ' + i.pending_actions.length + ' 项动作待调度。'
  return '本次快照未提供进一步说明。'
}

export function sessionText(s, paused) {
  if (s.stop_fail) return ['停会失败', 'red']
  if (s.git_state === 'delivered_unstopped') return ['已交回待停', 'violet']
  if (s.git_state === 'inflight_delivered') return ['回执在途', 'violet']
  if (paused && ['missing', 'exited'].includes(s.host_state)) return ['暂停挂起', 'muted']
  return (
    {
      running: ['运行中', 'green'],
      exited: ['退出待巡检', 'amber'],
      missing: ['未找到会话', 'amber'],
      unknown: ['状态未知', 'muted'],
    }[s.host_state] || ['未核实', 'muted']
  )
}
export const valueAt = (obj, key) => key.split('.').reduce((v, k) => v?.[k], obj)
export const listOf = (obj) => Object.entries(obj || {})
export const duration = (v) =>
  typeof v !== 'number'
    ? '未提供'
    : v < 60
    ? Math.round(v) + ' 秒'
    : v < 3600
    ? Math.round(v / 60) + ' 分钟'
    : Math.floor(v / 3600) + ' 小时 ' + Math.floor((v % 3600) / 60) + ' 分'
export const usd = (v) => (typeof v === 'number' ? '$' + v.toFixed(2) : '未提供')
export function scoped(data, scope) {
  const repos = data.repos.filter(
    (p) =>
      scope === '*' || (scope.startsWith('r:') ? scope.slice(2) === p.id : p.groups?.includes(scope.slice(2)))
  )
  const belongs = (id) => repos.some((r) => r.id === id)
  const issues = data.status.issues.filter((i) => belongs(i.repo))
  const offline = (data.status.offline_skipped_repos || []).filter(belongs)
  const missing = (data.status.incomplete_repos || []).filter(belongs)
  const uncovered = (data.uncoveredRepos || []).filter(belongs)
  const sessions = issues.flatMap((i) => (i.active_sessions || []).map((s) => ({ ...s, i })))
  return {
    issues,
    repos,
    offline,
    missing,
    uncovered,
    sessions,
    live: issues.filter((i) => !later(i)),
    todo: issues.filter(attention),
  }
}
// Only for an empty category after coverage and text filters have been checked.
export function emptyPool(view, filter, history) {
  if (filter === 'draft') return { title: '没有本地草稿', target: 'new', label: '新建需求草稿' }
  const partial = view.offline.length + view.uncovered.length + view.missing.length > 0
  const status = { all: '在办', backlog: '未开工', external: '待对账' }[filter] || buckets[filter] || '此类'
  const title = (partial ? '已查范围内' : '当前') + '暂无' + status + '需求'
  const ended = view.issues.length - view.live.length
  if (view.live.length && filter !== 'all')
    return { title, target: 'all', label: '查看全部未结束 ' + view.live.length }
  if (!history) return { title, target: 'history', label: '如何采集历史' }
  if (ended && filter !== 'ended') return { title, target: 'ended', label: '查看已结束 ' + ended }
  return { title, target: 'new', label: '新建需求草稿' }
}
// Keep each issue under its primary repository. A pending decision overlaps a lifecycle bucket.
export function portfolio(view) {
  const records = new Map(
    view.repos.map((repo) => [
      repo.id,
      {
        repo,
        gap: view.offline.includes(repo.id)
          ? '离线跳过'
          : view.uncovered.includes(repo.id)
          ? '未覆盖'
          : view.missing.includes(repo.id)
          ? '未查全'
          : '',
        counts: { active: 0, planned: 0, queue: 0, paused: 0, external: 0 },
        total: 0,
        todo: 0,
        ended: 0,
      },
    ])
  )
  for (const i of view.issues) {
    const r = records.get(i.repo)
    if (!r || i.draft) continue
    if (later(i)) {
      r.ended++
      continue
    }
    r.counts[bucket(i)]++
    r.total++
    if (attention(i)) r.todo++
  }
  for (const r of records.values()) if (r.gap && !r.total) r.total = null
  return [...records.values()]
}
export function uniqueRepo(data, id) {
  return data.repos.filter((p) => short(p.id) === short(id)).length > 1 ? id : short(id)
}
export function scopeOptions(data) {
  return [
    ['*', '全部工程'],
    ...Object.keys(data.groups).map((g) => ['g:' + g, '工程组 · ' + g]),
    ...data.repos.map((p) => ['r:' + p.id, uniqueRepo(data, p.id)]),
  ]
}
export const fileLayer = (data, p, src) =>
  src === '个人' ? data.personalPath : src === '工程' ? p.config?.repoPath : data.configPath
export function displayPath(path, a) {
  if (!path) return '未提供路径'
  return a.demo && a.win ? path.replace(/^~/, '%USERPROFILE%').replaceAll('/', '\\') : path
}

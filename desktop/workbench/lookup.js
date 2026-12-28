import { bucket, scoped, short, includes, inInbox, uniqueRepo } from '../prototype/model.js'

import { personalContext } from './scope.js'
import { machineLimit, limitText } from './capacity.js'
import { notesIn, reportsIn, reviewSummary, reviewBreakdown, plainTitle, allIdeas } from './retrospective.js'
import { availableDocs, hasText } from './reading.js'
export const examples = [
  ['backlog', '有哪些需求还没做', '未开工与全部未结束分开显示'],
  ['planned', 'xxnBot-v2 已规划', '只列该主仓的规划和需求'],
  ['progress', '当前进度', '打开当前范围的进度简报'],
  ['changes', '最近有什么变化', '比较两次查全工程的记录'],
  ['preferences', '我配置了什么', '直接查看已设偏好及其来源'],
  ['location', '配置在哪', '定位文件、层级和复核命令'],
  ['interval', '巡检间隔', '逐工程列出生效值和来源'],
  ['capacity', '名额', '全机主线、跟进与各工程组的名额占用'],
]
// The search palette is local. These exact phrases navigate to a filtered
// view of the same data; unrecognized wording falls through to normal search.
export function lookupContext(data, scope, q, currentRepo) {
  let view = scoped(data, scope)
  const terms = q.normalize('NFKC').trim().split(/\s+/)
  if (terms.length > 1) {
    for (let k = 0; k < terms.length; k++) {
      const word = terms[k].toLowerCase()
      const matching = view.repos.filter((r) => [r.id, short(r.id)].some((v) => v.toLowerCase() === word))
      if (matching.length === 1) {
        scope = 'r:' + matching[0].id
        view = scoped(data, scope)
        terms.splice(k, 1)
        break
      }
    }
  }
  const primary = scope.startsWith('r:') ? view.repos[0] : view.repos.find((r) => r.id === currentRepo)
  return {
    scope,
    view,
    terms,
    data,
    history: data.status.filter?.include_ended,
    primary,
    primaryName: primary ? uniqueRepo(data, primary.id) : '',
  }
}

export function questionFocus(terms) {
  const tab = terms.some((t) => /^(?:需求)?(?:原文|设计|正文)$/.test(t))
    ? 'design'
    : terms.includes('待办')
    ? 'deal'
    : ''
  if (!tab || !terms.some((t) => /#\d+$/.test(t))) return { terms }
  return { tab, terms: terms.filter((t) => !/^(?:需求)?(?:原文|设计|正文|待办)$/.test(t)) }
}

export function matchingSettings({ view, terms, data, scope }, items, current) {
  if (!terms[0]) return []
  const me = personalContext(data)
  const fields = items.filter((f) => {
    const candidates = f.kind === 'model' ? me.config.models?.[f.key.slice(7)]?.candidates || [] : []
    const text = [f.label, f.key, f.tab, f.group, ...candidates.flatMap((c) => [c.model, c.use])]
    return terms.every((term) => text.some((v) => includes(v, term)))
  })
  const repos = [...view.repos].sort((a, b) => Number(b.id === current) - Number(a.id === current))
  return fields.flatMap((item) => {
    // One personal-only value must not produce N identical hits.
    if (item.only === '个人' || item.kind === 'model') return [{ item, repo: me }]
    if (scope.startsWith('r:') || fields.length === 1) return repos.map((repo) => ({ item, repo }))
    if (item.prop || item.only === '登记') return [{ item, repo: null }]
    return [{ item, repo: me }]
  })
}

const excerpt = (text, term) => {
  const start = Math.max(0, text.toLowerCase().indexOf(term.toLowerCase()) - 13)
  return (
    (start ? '…' : '') +
    text
      .slice(start, start + 55)
      .replace(/\s+/g, ' ')
      .trim() +
    (text.length > start + 55 ? '…' : '')
  )
}
// Only the visible local snapshot is searched. No query is saved to a URL or app preferences.
export function findDocuments({ data, view, scope, terms }, notes = [], kind = 'all') {
  const term = terms.join(' ').trim()
  if (term.length < 2 || /^[^\s#]*#\d+(?:\s|$)/.test(term) || /^\d+$/.test(term)) return []
  const rows = []
  const add = (text, route) => {
    if (text && includes(text, term)) rows.push({ ...route, term, snippet: excerpt(text, term) })
  }
  const source = { data, view, scope, notes }
  if (kind !== 'settings') {
    for (const row of notesIn(source).scoped) {
      add([row.text, row.raw].join('\n'), {
        page: 'retro',
        options: { tab: '摩擦记录', note: row.id },
        title: plainTitle(row.text || row.raw),
        icon: 'chat',
        meta: '摩擦记录',
      })
    }
    for (const idea of allIdeas(source)) {
      add([idea.title, idea.proposal, idea.cause, idea.dest, ...idea.evidence].join('\n'), {
        page: 'retro',
        options: { tab: '改进跟踪', idea: idea.key },
        title: idea.title,
        icon: 'review',
        meta: '改进建议',
      })
    }
    for (const rep of reportsIn(source)) {
      add(rep.file?.text, {
        page: 'retro',
        options: { tab: '复盘报告', plan: rep.plan, raw: true, readTerm: term },
        title: rep.title,
        icon: 'chart',
        meta: '复盘报告',
      })
    }
  }
  const personal = data.library
  const settings = (file, title, options, repo) => {
    if (!hasText(file)) return
    const opt = { ...options, raw: true, readTerm: term }
    if (repo) opt.documentRepo = repo.id
    add(file.text, {
      title,
      options: opt,
      page: 'settings',
      id: repo?.id,
      icon: 'file',
      meta: repo ? uniqueRepo(data, repo.id) : '我的个人设置',
    })
  }
  settings(personal?.personal, '个人偏好原文', { tab: '文件与覆盖', expandFile: '个人' })
  settings(personal?.hints, '个人 Hints', { tab: '提示词', hint: 'personal' })
  for (const p of view.repos) {
    settings(p.library?.project, '工程偏好原文', { tab: '文件与覆盖', expandFile: '工程' }, p)
    for (const d of availableDocs(data, p).slice(0, 2))
      settings(d.file, d.title + ' Hints', { tab: '提示词', hint: d.id }, p)
  }
  if (kind !== 'settings') {
    for (const i of view.issues)
      add(i.design?.text || i.requestText, {
        i,
        title: i.title,
        meta: (i.design?.text ? '设计' : '需求原文') + ' · ' + uniqueRepo(data, i.repo) + ' #' + i.number,
        id: i.repo,
      })
  }
  return rows
}
export function intent({ view, terms, history, primary, primaryName, data, scope, notes }) {
  // Normalize only navigation phrases. Full-text and exact issue lookups always retain the user's input.
  const raw = terms
    .join('')
    .toLowerCase()
    .replace(/[。?!！？，,、]+/g, '')
  const query = raw
    .replace(/^(?:我想看(?:看)?|我想知道|我想查(?:看)?|请帮我看(?:看)?|帮我查(?:一下)?|我想|看一下|看看)/, '')
    .replace(/(?:到底|究竟|目前)/g, '')
    .replace(/(?:一下|呢|呀|吗)$/, '')
  const { live, issues, todo, repos } = view
  const gaps = new Set([...view.offline, ...view.missing, ...view.uncovered])
  const unknown = !issues.length && gaps.size === repos.length
  const prefix = gaps.size ? '已查 · ' : ''
  const count = (key) => live.filter((i) => bucket(i) === key).length
  const hits = []
  const push = (page, options, title, meta, icon) => hits.push({ page, options, title, meta, icon })
  const number = (n) => (unknown ? '' : ' · ' + n + ' 条')
  const coverage = (desc) => (unknown ? '范围未覆盖 · 请核实' : prefix + desc)
  const pool = (filter, label, n, description = '在需求池查看') =>
    push('issues', { filter }, label + number(n), coverage(description), 'stack')
  const matches = (...values) => values.includes(raw) || values.includes(query)
  if (
    matches(
      '需求总数',
      '全部需求',
      '所有需求',
      '需求概况',
      '有多少需求',
      '需求有多少',
      '总共有多少需求',
      '需求一共有多少',
      '一共有多少需求',
      '我的需求',
      '我的所有需求',
      '我有多少需求'
    )
  ) {
    if (history)
      pool(
        'total',
        '全部需求',
        issues.length,
        live.length + ' 未结束 · ' + (issues.length - live.length) + ' 已结束'
      )
    else
      push(
        'issues',
        { filter: 'all' },
        '未结束' + number(live.length),
        coverage('本次未读取已结束需求'),
        'stack'
      )
  }
  if (
    matches(
      '需求设计',
      '设计原文',
      '需求原文',
      '需求正文',
      '设计方案',
      '我的需求设计',
      '我是怎么设计的',
      '我怎么设计的'
    )
  ) {
    push(
      'issues',
      { filter: history ? 'total' : 'all', mode: 'read' },
      '阅读需求设计',
      coverage(
        issues.filter((i) => i.design?.text || i.requestText).length +
          ' 条有正文' +
          (history ? '' : ' · 仅未结束')
      ),
      'file'
    )
  }
  const planned = count('planned'),
    queued = count('queue')
  const todoQuestion = matches(
    '还没做',
    '没做',
    '有哪些需求还没做',
    '还没做的需求',
    '哪些需求还没做',
    '还有什么没做',
    '哪些没做',
    '还有哪些没做',
    '还有哪些需求还没做',
    '还有哪些需求没做',
    '有哪些需求没做',
    '还剩什么'
  )
  if (
    !raw ||
    todoQuestion ||
    matches('未开工', '未开始', '还没开始', '有哪些需求还没开工', '还没开工的需求', '尚未开工')
  ) {
    pool('backlog', '未开工', planned + queued, '已规划 ' + planned + ' · 待规划 ' + queued)
  }
  if (
    todoQuestion ||
    matches(
      '没做完',
      '哪些还没做完',
      '还有哪些没做完',
      '有哪些需求没做完',
      '哪些需求还没完成',
      '哪些需求没做完',
      '还没做完的需求',
      '未结束',
      '未完成',
      '未完成的需求',
      '所有未结束',
      '全部在办',
      '在办需求'
    )
  )
    pool('all', '全部未结束', live.length, '含推进中和已暂停')
  if (
    matches(
      '已规划',
      '待开工',
      '已规划的需求',
      '规划了哪些需求',
      '哪些已规划',
      '已经规划的需求',
      '规划了什么',
      '已排期'
    )
  )
    pool('planned', '已规划', planned, '已有路线，尚未开工')
  if (matches('待规划', '未规划', '哪些还没规划', '还没规划的需求'))
    pool('queue', '待规划', queued, '已登记，等待规划')
  if (matches('已暂停', '暂停的需求', '暂停了什么')) pool('paused', '已暂停', count('paused'))
  if (
    matches(
      '正在做什么',
      '我在做的需求有多少',
      '我正在做什么',
      '我现在在做什么',
      '需求在做什么',
      '有哪些需求在做',
      '有多少需求在做',
      '我在做的需求',
      '有哪些需求正在做',
      '我正在做的',
      '正在做的',
      '在做什么',
      '哪些正在做',
      '推进中',
      '进行中',
      '现在在干什么',
      '正在做的需求',
      '正在做',
      '在做的需求'
    )
  )
    pool('active', '推进中', count('active'), '含等待确认和阻塞')
  if (matches('已结束', '已结束的需求', '历史需求', '过往需求')) {
    if (history) pool('ended', '已结束', issues.length - live.length, '查看历史需求')
    else push('issues', { filter: 'ended' }, '已结束', '本次未读取历史', 'clock')
  }
  const inbox = (filter, label, detail) =>
    push(
      'inbox',
      { filter },
      label + number(todo.filter((i) => inInbox(i, filter)).length),
      coverage(detail),
      'inbox'
    )
  if (
    matches(
      '待办',
      '需要我处理',
      '哪些需要我处理',
      '需要我处理的',
      '我需要处理什么',
      '有哪些需要我处理的',
      '待我处理的',
      '哪些在等我',
      '谁在等我',
      '待我处理',
      '哪些要我处理',
      '有哪些待办',
      '哪些需要处理'
    )
  )
    inbox('全部', '待我处理', '确认、提问与阻塞')
  if (
    matches(
      '等我确认',
      '待确认',
      '待我确认',
      '哪些需要我确认',
      '有哪些需求等我确认',
      '有谁在等我',
      '需要我确认'
    )
  )
    inbox('待确认', '待确认', '等待答复或决策')
  if (matches('卡在哪里', '有阻塞', '阻塞', '有什么阻塞', '有哪些阻塞', '卡住了', '哪里卡住了'))
    inbox('有阻塞', '有阻塞', '阻塞与待对账')
  if (
    matches(
      '进度',
      '进展',
      '到哪了',
      '什么进度',
      '当前进度',
      '现在什么进度',
      '目前什么进度',
      '整体进度',
      '进度怎么样',
      '进展如何',
      '工作进度',
      '现在的进度'
    )
  )
    push(
      'digest',
      { mode: 'all' },
      '进度简报',
      coverage(live.length + ' 条未结束 · ' + todo.length + ' 条待处理'),
      'note'
    )
  if (
    !raw ||
    matches(
      '上次以来',
      '变化',
      '有什么变化',
      '有啥变化',
      '最近变化',
      '最新进展',
      '上次以来的变化',
      '最近有什么变化'
    )
  )
    push('digest', { mode: 'diff' }, '上次以来', '需求与配置变化', 'clock')
  if (
    !raw ||
    matches(
      '我配置了什么',
      '配置是什么',
      '我配了什么',
      '我的配置是什么',
      '我的配置是什么样的',
      '我的配置详情',
      '我配了哪些',
      '我配置了哪些',
      '我现在的配置',
      '配置了什么',
      '配置了哪些',
      '已设偏好',
      '我的设置',
      '我的配置',
      '生效配置',
      '生效偏好',
      '当前配置'
    )
  )
    push(
      'settings',
      { tab: '总览', summaryMode: 'prefs', repo: primary?.id },
      '已设偏好',
      '生效值与来源',
      'tune'
    )
  if (
    matches(
      '配置在哪',
      '配置在哪改',
      '在哪改配置',
      '怎么改配置',
      '配置怎么改',
      '在哪里改配置',
      '配置在哪里',
      '配置文件',
      '在哪里配置',
      '配置路径',
      '怎么调整',
      '要怎么调整',
      '如何调整',
      '哪里配置',
      '怎么配置',
      '配置文件在哪'
    )
  )
    push(
      'settings',
      { tab: '文件与覆盖', repo: primary?.id },
      '偏好与原文',
      primaryName ? primaryName + ' · 配置位置' : '我的个人偏好 · 按工程查看覆盖',
      'file'
    )
  if (repos.length > 1 && matches('配置差异', '工程差异', '哪些配置不同', '工程对比', '配置对比'))
    push(
      'settings',
      { tab: '总览', summaryMode: 'diff', repo: primary?.id },
      '工程差异',
      '比较生效值与来源',
      'tune'
    )
  if (
    matches(
      '谁在跑',
      '在跑的会话',
      '活跃会话',
      '有哪些活跃会话',
      '正在运行',
      '运行中',
      '哪些会话在跑',
      '现在谁在工作'
    )
  ) {
    const observed = view.sessions.filter(
      (s) => s.host_state === 'running' && s.git_state === 'running'
    ).length
    push(
      'runtime',
      { tab: '会话' },
      '会话与运行情况',
      coverage(view.sessions.length + ' 个会话 · 确认运行 ' + observed + ' 个'),
      'run'
    )
  }
  if (matches('名额', '并发名额', '排队', '为什么没开工', '等名额', '调度与排队', '并发占用'))
    push('runtime', { tab: '调度与排队', expand: true }, '调度与排队', '全机并发与等待原因', 'run')
  if (matches('维护了什么', '维护了哪些工程', '我维护了什么', '工程清单', '有哪些工程', '所有工程'))
    push('repos', { panel: 'work' }, '工程清单', repos.length + ' 个工程 · 按主仓统计', 'folder')
  if (
    matches(
      '绑定',
      '我绑定的工程',
      '我绑定了哪些工程',
      '绑定的工程有哪些',
      '初始化的工程有哪些',
      '哪些工程绑定了',
      '哪些工程已经初始化',
      '哪些工程已初始化',
      '哪些工程已绑定',
      '初始化的工程',
      '已绑定',
      '初始化',
      '接入',
      '绑定与初始化',
      '绑定工程',
      '绑定的工程',
      '工程初始化',
      '工程接入',
      '有哪些工程已初始化',
      '维护了哪些工程'
    )
  )
    push(
      'repos',
      { panel: 'setup' },
      '绑定与初始化',
      repos.filter((p) => p.bound).length +
        ' 个已确认绑定 · ' +
        repos.filter((p) => p.setup === 'ready').length +
        ' 个就绪',
      'folder'
    )
  if (matches('按工程', '按工程看', '按工程统计', '工程进度'))
    push('repos', { panel: 'work' }, '工程需求分布', '分工程看推进中、未开工与待处理', 'grid')
  if (matches('工程组', '分组')) push('repos', { panel: 'groups' }, '工程组', '查看每组包含的工程', 'folder')
  const settings = (tab, title, meta, opts = {}, icon = 'tune') =>
    push('settings', { tab, ...opts }, title, meta, icon)
  if (
    matches(
      '改了影响谁',
      '影响谁',
      '修改范围',
      '作用范围',
      '所有人生效吗',
      '所有人生效',
      '改了之后谁生效',
      '修改影响',
      '生效范围',
      '改了谁生效',
      '覆盖关系'
    )
  ) {
    settings('文件与覆盖', '设置来源与影响范围', '区分查看范围、个人默认和工程覆盖')
  }
  if (
    matches(
      '模型',
      '角色',
      '模型配置',
      '配置模型',
      '我的模型',
      '角色模型',
      '模型列表',
      '模型怎么配',
      '模型怎么改',
      '我想改模型',
      '我配了什么模型',
      '我配置了什么模型',
      '配了什么模型',
      '模型是什么',
      '用的什么模型',
      '模型设置',
      '配置了哪些模型',
      '我配置了哪些模型',
      '我配了哪些模型',
      '改模型怎么配',
      '怎么改模型',
      '怎么配模型',
      '模型怎么配置',
      '如何配置模型',
      '我的模型配置',
      '改模型',
      '换模型',
      '模型分工',
      'models',
      'model'
    )
  ) {
    const stage = personalContext(data).config?.models?.stage
    const first = stage?.candidates?.[0]?.model
    const answer = first
      ? '通用阶段 · ' + first + (stage.count > 1 ? ' +' + (stage.count - 1) : '')
      : stage?.count
      ? '通用阶段 · 名称未采集'
      : stage
      ? '通用阶段 · 沿用工具默认'
      : '个人设置未核实'
    settings('角色模型', '角色模型', answer, { highlight: 'models.stage' }, 'cpu')
  }
  if (
    matches(
      '流程',
      '确认',
      '确认流程',
      '流程配置',
      '流程确认',
      '确认与流程',
      '停点',
      '确认点',
      '在哪停',
      '改流程',
      '配流程',
      '流程怎么配',
      '确认怎么配',
      '怎么改流程',
      '开工条件',
      '哪些要确认'
    )
  )
    settings('确认与流程', '确认与流程', '按阶段查找停点与确认规则', {}, 'branch')
  if (
    matches(
      '并发',
      '巡检',
      '巡检配置',
      '巡检怎么配',
      '改巡检',
      '配巡检',
      '并发怎么配',
      '配并发',
      '改并发',
      '并发配置',
      '并发与巡检',
      '并发上限',
      '提醒',
      '巡检周期'
    )
  ) {
    const intervals = [...new Set(repos.map((p) => p.config?.effective?.patrol?.interval_minutes))]
    const interval =
      intervals.length > 1 ? '按工程' : intervals[0] != null ? intervals[0] + ' 分钟' : '未核实'
    const limit = limitText(machineLimit(data, 'max_mainline_sessions'))
    settings(
      '并发与巡检',
      '并发与巡检',
      '全机主线上限 ' + limit + ' · 巡检 ' + interval,
      {
        highlight: query.includes('巡检')
          ? 'patrol.interval_minutes'
          : query === '提醒'
          ? 'patrol.stale_minutes'
          : 'concurrency.max_mainline_sessions',
      },
      'run'
    )
  }
  if (matches('群跟进', '跟进')) settings('群跟进', '群跟进', '查看提醒规则与时间')
  if (matches('轨道', '仓库设置', '工程与轨道')) settings('工程与轨道', '工程与轨道', '登记、分支与平台策略')
  if (
    matches(
      '我的偏好',
      '我个人的偏好',
      '我的个人偏好',
      '个人的偏好',
      '个人',
      '个人偏好',
      '个人配置',
      '个人设置',
      '个人偏好原文',
      '偏好原文',
      '偏好',
      '个人原文',
      'preferences.yaml',
      '配置'
    )
  )
    settings(
      '文件与覆盖',
      '我的个人偏好',
      '已设偏好与原文',
      { expandFile: '个人', raw: query.includes('原文') || query === 'preferences.yaml' },
      'file'
    )
  const perRepo = (tab, title, meta, opts = {}) =>
    repos.forEach((r) =>
      settings(tab, title, uniqueRepo(data, r.id) + ' · ' + meta, { documentRepo: r.id, ...opts }, 'file')
    )
  if (
    matches(
      '工程偏好',
      '工程配置',
      '工程偏好原文',
      '工程的偏好',
      '我的工程偏好',
      '工程覆盖',
      '偏好',
      '覆盖',
      '继承',
      '层级',
      '层级对照',
      '配置'
    )
  )
    perRepo('文件与覆盖', '工程偏好', '对照层级与生效值', { raw: query.includes('原文') })
  const hints = matches('hints', '提示词', '提示', 'hint', 'hints.md')
  if (hints || matches('个人hints', '我的hints', '我的个人hints', '个人提示', '个人提示词', '个人hint'))
    settings('提示词', '个人 Hints', '本机各工程通用', { hint: 'personal' }, 'file')
  if (hints || matches('团队hints', '我的团队hints', '团队提示', '团队提示词', '工程hints', '团队hint'))
    perRepo('提示词', '团队 Hints', '随工程共享', { hint: 'team' })
  if (hints || matches('本机hints', '本地hints', '分仓提示', '本机分仓', '本机分仓hints', 'hints.local.md'))
    perRepo('提示词', '本机分仓 Hints', '本机当前仓库', { hint: 'local' })
  const retro = (tab, name, meta, opts = {}) => push('retro', { tab, ...opts }, name, meta, 'chart')
  if (
    matches(
      '复盘',
      '盘点',
      '水位',
      '复盘水位',
      '待复盘',
      '需要复盘',
      '哪几个需要复盘',
      '哪个工程需要复盘',
      '哪些工程需要复盘',
      '哪些工程还没复盘',
      '哪些工程该复盘了',
      '哪些没复盘',
      '哪些工程没复盘',
      '还有多少需求没复盘',
      '待盘点',
      '没复盘',
      '未复盘',
      '还有多少没复盘'
    )
  ) {
    const sum = reviewSummary(data, repos)
    const byProject = query.includes('工程') || query.includes('哪几个')
    const summary =
      sum.total == null
        ? '待盘点'
        : '待盘点 · ' + (byProject ? sum.affected + ' 个工程 / ' : '') + sum.total + ' 条'
    retro(
      '待盘点',
      summary,
      sum.total == null && repos.length === 1
        ? sum.rows[0]?.reason || '历史或水位待核实'
        : reviewBreakdown(sum)
    )
    if (byProject) {
      for (const row of sum.rows.filter((r) => r.quantity > 0)) {
        const label = !row.at
          ? '首次 ' + row.quantity + ' 条'
          : [
              row.after.length && '新增 ' + row.after.length + ' 条',
              row.late.length && '补结 ' + row.late.length + ' 条',
            ]
              .filter(Boolean)
              .join(' · ')
        retro('待盘点', uniqueRepo(data, row.repo.id), label, { water: row.repo.id })
      }
    }
  }
  if (
    matches(
      '复盘',
      '摩擦',
      '整体摩擦',
      '整体性的摩擦',
      '全局摩擦',
      '摩擦在哪里看',
      '我的摩擦',
      '全局摩擦记录',
      '便签',
      '摩擦记录',
      '我的摩擦记录',
      '复盘便签'
    )
  ) {
    const global = query.includes('全局') || query.includes('整体')
    const all = global || scope === '*'
    const available = notesIn({ data, view, scope: global ? '*' : scope, notes })
    const suffix = all && available.unbound ? ' · 未关联工程 ' + available.unbound + ' 条' : ''
    hits.push({
      page: 'retro',
      options: { tab: '摩擦记录' },
      title: global ? '全部摩擦记录' : '摩擦记录',
      meta: available.available
        ? available.scoped.length + ' 条' + suffix
        : available.scoped.length
        ? '草稿 ' + available.scoped.length + ' 条 · 记录未采集'
        : '记录未采集',
      icon: 'chat',
      scope: global ? '*' : scope,
    })
  }
  if (matches('复盘', '复盘报告', '报告', '复盘结果', '复盘记录'))
    retro('复盘报告', '复盘报告', '关键结论与完整原文')
  if (matches('复盘', '改进', '改进跟踪', '优化', '改进建议', '优化管理', '跟踪', '复盘结果'))
    retro('改进跟踪', '改进跟踪', '从问题、建议到验证')
  if (matches('交付记录', '已完成', '完成', '哪些完成了', '完成的需求', '已放弃', '放弃', '暂停收尾')) {
    const result = query.includes('放弃')
      ? '放弃'
      : query === '暂停收尾'
      ? '暂停'
      : query === '交付记录'
      ? '全部'
      : '完成'
    retro(
      '交付记录',
      result === '全部' ? '交付记录' : result === '暂停' ? '暂停收尾' : '已' + result,
      history ? coverage('收尾结果与复盘证据') : '本次未读取历史',
      { result }
    )
  }
  return hits
}

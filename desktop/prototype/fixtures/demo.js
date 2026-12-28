import { withExamples } from './examples.js'
import { slots, listOf } from './model.js'
export const scenes = [
  ['daily', '多工程并行', '同时查进展、回答提问、处理阻塞，比较四个工程的配置。'],
  ['single', '单项推进', '一条需求在办，会话状态未知，另有一个工程离线。'],
  ['partial', '覆盖不全', '查看离线、未查全和缺账号的不同提示，并核对主干合并冲突。'],
  ['planned', '准备开工', '已记录路线和待规划需求同时存在，还没有正在执行的任务。'],
  ['idle', '空闲与复盘', '当前没有未结束需求。回看历史交付、返工与成本。'],
]
export function demoState(scene = 'daily') {
  const names = ['xxnBot-v2', 'xxn-lite-loop', 'xxn-personal', 'xxnDesgin']
  const groups = ['xxnbot', 'loop', 'personal', 'design']
  const repos = names.map((name, n) => {
    const path = '~/Projects/' + name
    const eff = {
      confirm: { 承接: '关', 需求设计: '开', 确认开工: '关', 合并进基线: '关', 合并主分支: '开' },
      gates: {
        进入需求规划: '自动',
        进入阶段交付: '自动',
        进入环境验证: n === 0 ? '停' : '自动',
        进入上线准备: '自动',
      },
      review_limit: n === 0 ? 3 : 2,
      retro: n !== 1,
      prod_verify: false,
      concurrency: { max_mainline_sessions: 6, max_group_mainline_sessions: 2, max_follow_sessions: null },
      patrol: {
        interval_minutes: 15,
        grace_seconds: 120,
        ci_pending_grace_seconds: 300,
        context_pct: 70,
        unit_context_pct: null,
        max_turns: 60,
        stale_minutes: 60,
        bell_reminder_minutes: 15,
        user_wait_reminder_hours: 24,
      },
      follow: {
        poll_interval_minutes: 15,
        work_hours: '09:00-20:00',
        workdays_only: true,
        readonly_probe_hints: [
          '先核对最近一次检查时间，标明信息来源。',
          '没有新进展时，保留上次承诺的时间点。',
        ],
      },
    }
    const src = {}
    const visit = (obj, pre = '') =>
      listOf(obj).forEach(([k, v]) => {
        const key = pre + k
        if (v && typeof v === 'object' && !Array.isArray(v)) visit(v, key + '.')
        else
          src[key] =
            (n === 0 && ['gates.进入环境验证', 'review_limit'].includes(key)) ||
            (n === 3 && key === 'confirm.确认开工')
              ? '工程'
              : (key.startsWith('concurrency.max_') && v !== null) ||
                [
                  'follow.readonly_probe_hints',
                  'confirm.承接',
                  'confirm.确认开工',
                  'gates.进入环境验证',
                  'gates.进入阶段交付',
                  'gates.进入上线准备',
                  'review_limit',
                ].includes(key)
              ? '个人'
              : n === 1 && key === 'retro'
              ? '工程'
              : '内置'
      })
    visit(eff)
    const models = Object.fromEntries(
      Object.keys(slots).map((k) => [
        k,
        ['stage', 'delivery', 'scheduler', 'patrol', 'subagent'].includes(k)
          ? { count: k === 'delivery' ? 2 : 1, source: '个人' }
          : {
              count: ['intake', 'planning', 'verification', 'release'].includes(k) ? 1 : 0,
              source: ['intake', 'planning', 'verification', 'release'].includes(k)
                ? '沿用 stage'
                : '宿主默认',
            },
      ])
    )
    return {
      id: 'studio/' + name,
      path,
      groups: [groups[n]],
      forge: n === 3 ? 'gitlab' : 'github',
      owner: '已单独设置',
      track: 'main',
      ci: n === 3 ? ['pipeline'] : ['CI Result'],
      tracks: {
        main: { base: 'main', ...(n === 0 ? { test: 'test' } : {}), release: 'main' },
        ...(n === 0
          ? { release: { base: ['release/*'], default_base: 'release/v2', release: ['release/*'] } }
          : {}),
      },
      method: 'squash',
      allowMerge: n === 1,
      allowNoCi: false,
      allowOffline: false,
      config: {
        ok: true,
        overrides:
          n === 0
            ? {
                'gates.进入环境验证': { personal: '自动', repo: '停' },
                review_limit: { personal: 2, repo: 3 },
              }
            : {},
        files: { 个人: '已加载', 工程: n !== 2 ? '已加载' : '未配置' },
        personalKeys: Object.keys(src).filter(
          (k) => src[k] === '个人' || ['gates.进入环境验证', 'review_limit', 'confirm.确认开工'].includes(k)
        ),
        sources: src,
        effective: eff,
        models,
        conflicts: n === 0 ? 2 : 0,
        repoPath: path + '/.xxn-loop/preferences.yaml',
      },
    }
  })
  const stages = ['需求承接', '需求规划', '阶段交付', '环境验证', '上线准备']
  const projects = [
    [
      0,
      482,
      '文件预览与划词批注',
      '实证',
      3,
      'running',
      '验证批注跨版本保留、撤销和再编辑。',
      '在两种桌面环境中复核文件预览与批注。',
    ],
    [
      1,
      336,
      '跨仓需求的合并前校验',
      '定型',
      4,
      'merge',
      '汇总多仓候选版本，合并前重新核对每个仓库的检查结果。',
      '核对目标版本后，决定是否由你手动合入主分支。',
    ],
    [
      2,
      24,
      '每周回顾与待办聚合',
      '定型',
      2,
      'running',
      '把本周已完成与未完成事项按工程归类。',
      '完成去重规则与周报页面的独立验收。',
    ],
    [
      3,
      68,
      '组件库版本对比',
      '定型',
      1,
      'design',
      '列出两个版本之间的组件参数、行为与示例差异。',
      '确认只读差异视图，以及移除字段的展示规则。',
    ],
    [
      0,
      491,
      '会话搜索与历史定位',
      '定型',
      2,
      'blocked',
      '支持按关键词回到原会话中的具体消息。',
      '补齐索引重建场景后再验证跳转位置。',
    ],
    [
      1,
      341,
      '巡检提醒按工程组聚合',
      '直行',
      2,
      'running',
      '多仓同时出现提醒时，按所属组统一收拢。',
      '复核离线仓和未知快照的提醒分流。',
    ],
    [
      3,
      73,
      '设计标注的批量归档',
      '直行',
      2,
      'ready',
      '选择一组已解决标注后批量归档。',
      '调度核对远端检查，合入需求基线。',
    ],
    [0, 498, '会话标签与置顶分组', '定型', 0, 'planned', '通过标签快速收拢同一类会话。'],
    [1, 352, '工作树回收记录查询', '实证', 0, 'planned', '回收失败后保留原因和复查入口。'],
    [2, 28, '个人日历的周视图', '定型', 0, 'planned', '一屏查看日程冲突与可用时段。'],
    [3, 81, '画板导出预设', '直行', 0, 'planned', '记住画板尺寸和最近的导出格式。'],
    [0, 504, '通知免打扰时段', '定型', 0, 'planned', '按工作时段管理提醒。'],
    [2, 32, '会议纪要转成待办', null, 0, 'queue'],
    [1, 357, '按里程碑汇总交付记录', null, 0, 'queue'],
    [0, 510, '在多个窗口间转移草稿', null, 0, 'queue'],
    [3, 62, '离线字体包管理', '实证', 1, 'paused', '统一展示本机已有字体与缺失字重。'],
    [2, 18, '每日简报的来源筛选', '直行', 5, 'ended'],
    [1, 314, '跨仓依赖关系校验', '实证', 5, 'ended'],
    [0, 452, '附件拖入时预览文件信息', '定型', 5, 'ended'],
    [3, 55, '更换画板默认背景', '直行', 2, 'dropped'],
  ]
  const issues = projects.map(([idx, number, title, tier, pos, state, goal, next], j) => {
    const repo = repos[idx].id,
      issue = repo + '#' + number,
      ended = ['ended', 'dropped'].includes(state),
      stopped = ['planned', 'queue', 'paused'].includes(state),
      ask = ['merge', 'design'].includes(state),
      blocked = state === 'blocked'
    const route = tier
      ? stages
          .map((name, k) => ({
            name,
            id: k === 2 ? '3.1' : String(k + 1),
            done: k < pos,
            current: !ended && !stopped && k === pos,
            attempts: k < pos || (!stopped && k === pos) ? (blocked && k === 2 ? 2 : 1) : 0,
          }))
          .filter((s, k) => tier !== '直行' || k > 1)
      : []
    const unit = route.find((t) => t.current),
      current_unit = unit
        ? {
            name: unit.name,
            id: unit.id,
            kind: 'stage',
            attempt: unit.attempts,
            status: ask
              ? 'waiting_confirm'
              : blocked
              ? 'blocked'
              : state === 'ready'
              ? 'ready_to_merge'
              : 'running',
          }
        : null
    const q =
      state === 'merge'
        ? {
            topic: '合并主分支',
            pr: 348,
            head: '41b62cd3d77889116414e923008fa057bda7ef31',
            options: ['人工合入', '暂不合入'],
            recommendation: '人工合入',
          }
        : { topic: '需求设计', options: ['同意设计', '补充测试期望', '退回修改'], recommendation: '同意设计' }
    const active_sessions =
      state === 'running'
        ? [{ unit: unit.id, attempt: 1, session: '阶段', git_state: 'running', host_state: 'running' }]
        : []
    const conf = ask
      ? [
          {
            ...q,
            stage: unit.id,
            summary:
              state === 'merge'
                ? '候选版本已完成环境验证，是否准备手动合入 main？'
                : '本期只展示差异，暂不提供自动迁移。是否按这个范围继续？',
          },
        ]
      : []
    const history = {
      plan_versions: tier ? 1 : 0,
      review_rounds: blocked ? 2 : Math.max(0, pos - 1),
      reopen_count: blocked ? 1 : 0,
      review_blocking_rounds: blocked ? 1 : 0,
      merged_prs: pos >= 3 ? [{ pr: number + 1, unit: '3.1', repo }] : [],
      follow: { active: false },
    }
    const sample = ended && state !== 'dropped',
      n = j - 14
    const cost_breakdown = sample
      ? {
          有效交付: { cost_usd: 2 * n, total_tokens: 62200 * n },
          审稿返工: { cost_usd: n / 2, total_tokens: 10800 * n },
          控制面: { cost_usd: 0.1 * n, total_tokens: 3400 * n },
          total: { cost_usd: 2.6 * n, total_tokens: 76400 * n },
        }
      : null
    const duration_breakdown = sample
      ? {
          有效施工: { seconds: 1500 * n, active_seconds: 1500 * n },
          审稿返工: { seconds: 300 * n, active_seconds: 300 * n },
          控制面调度: { seconds: 180 * n, active_seconds: 180 * n, silent_idle_seconds: 530 * n },
          '外部 CI 与人工等待': { seconds: 800 * n, ci_wait_seconds: 350 * n, human_wait_seconds: 450 * n },
        }
      : null
    return {
      issue,
      repo,
      repos: [repo],
      title,
      number,
      lifecycle: ended ? '已结束' : stopped ? '未开工/已停' : '在跑',
      state: ended ? 'closed' : 'open',
      run: state === 'paused' ? 'off' : stopped ? null : 'on',
      plan: tier
        ? {
            version: 1,
            tier,
            review_limit: blocked ? 2 : repos[idx].config.effective.review_limit,
            retro: tier === '实证',
          }
        : null,
      stages: route,
      current_unit,
      active_sessions,
      waiting: ask
        ? [{ on: '用户', why: q.topic }]
        : blocked
        ? [{ on: '搭档', why: '复核第二轮验收阻塞项' }]
        : active_sessions.length
        ? [{ on: '会话' }]
        : [],
      unanswered_asks: conf,
      blocked,
      blockers: blocked
        ? [
            {
              kind: 'review_limit_locked',
              summary: '独立验收已达本单 2 轮上限。重建索引后仍有一处历史消息跳转偏移。',
            },
          ]
        : [],
      pending_actions: state === 'ready' ? [{ type: '合进基线', unit: '3.1' }] : [],
      history,
      goal,
      next,
      demoHint: state === 'design' ? '范围与测试期望' : null,
      open_problems: blocked ? [{ pid: 'P-2', state: '待修', triage: '修' }] : [],
      design: pos > 0 ? { version: 1, baseline_established: pos > 1 } : null,
      closed: ended ? { result: state === 'dropped' ? '放弃' : '完成' } : null,
      cost_breakdown,
      duration_breakdown,
    }
  })
  issues[2].history.follow = { active: true, summaries_count: 3, commitments_count: 2 }
  issues[2].active_sessions.push({
    unit: '跟进',
    attempt: 1,
    session: '跟进',
    git_state: 'running',
    host_state: 'running',
  })
  issues[1].history.follow = { active: false, summaries_count: 1, commitments_count: 1 }
  issues[1].repos = [repos[1].id, repos[0].id]
  issues[5].repos = [repos[1].id, repos[0].id]
  const changes = {
    at: null,
    compared: repos.map((p) => p.id),
    unseen: {},
    issues: [
      { issue: issues[0].issue, kind: 'changed', fields: ['阶段'], before: '阶段交付' },
      { issue: issues[1].issue, kind: 'changed', fields: ['等待'], before: '上线准备' },
      { issue: issues[12].issue, kind: 'seen', fields: [], before: '' },
      { issue: issues[16].issue, kind: 'closed', fields: ['生命周期'], before: '收尾中' },
    ],
    config: [{ repo: repos[0].id, keys: ['review_limit'] }],
  }
  const data = {
    demo: true,
    scene,
    changes,
    capturedAt: null,
    version: '4.1.2',
    groups: Object.fromEntries(groups.map((g, j) => [g, [repos[j].id]])),
    repos,
    status: {
      issues,
      offline_skipped_repos: [],
      incomplete_repos: [],
      filter: { include_ended: true },
      summary: { idle: false, patrol_needed: true },
    },
    configPath: '~/.xxn-loop/.loop-config.json',
    personalPath: '~/.xxn-loop/preferences.yaml',
    warnings: [],
  }
  const s = data.status
  if (scene === 'daily') return withExamples(data)
  data.changes = null
  if (scene === 'single') {
    const current = issues[0]
    current.active_sessions[0].host_state = 'unknown'
    current.current_unit.name = '跨设备验证划词批注、撤销与历史版本联动'
    current.next = '台账显示运行中，本次快照未取得会话观测。请在会话页核对。'
    s.offline_skipped_repos = [repos[3].id]
    repos[3].allowOffline = true
    s.issues = issues.filter((i) => i === current || (i.closed && i.repo !== repos[3].id))
  } else if (scene === 'partial') {
    s.offline_skipped_repos = [repos[3].id]
    repos[3].allowOffline = true
    s.incomplete_repos = [repos[2].id]
    data.uncoveredRepos = [repos[1].id]
    repos[1].owner = '未设置'
    repos[1].forge = 'gitlab'
    const blocked = issues[4]
    blocked.waiting = [{ on: '用户', why: '主干合并冲突' }]
    blocked.unanswered_asks = [
      {
        topic: '合并主分支',
        stage: '5',
        summary: '请确认候选版本是否合入主干。',
        options: ['人工合入', '暂不合入'],
      },
      {
        topic: '主干合并冲突',
        stage: '5',
        summary: '候选分支与目标分支有冲突，如何处理？',
        options: ['转入修复', '改计划', '暂停收尾', '放弃'],
        recommendation: '转入修复',
      },
    ]
    blocked.current_unit = { name: '上线准备', id: '5', kind: 'stage', attempt: 1, status: 'waiting_confirm' }
    blocked.stages = issues[1].stages.map((s) => ({ ...s }))
    blocked.next = '请决定如何处理合并冲突，再重新核对目标和候选版本。'
    blocked.blocked = false
    blocked.blockers = []
    blocked.open_problems = []
    s.issues = issues.filter((i) => i.repo === repos[0].id)
  } else if (scene === 'planned' || scene === 'idle') {
    if (scene === 'planned') {
      repos[1].config.effective.patrol.interval_minutes = 20
      repos[1].config.sources['patrol.interval_minutes'] = '工程'
    }
    s.issues = issues.filter(
      (i) => i.closed || (scene === 'planned' && i.lifecycle === '未开工/已停' && i.run == null)
    )
    s.summary = { idle: true, patrol_needed: false }
  }
  return withExamples(data)
}

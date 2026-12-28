import { valueAt, short } from './model.js'
import { serial } from './preferences.js'

const designExamples = {
  482: [
    '文档更新后，再次打开同一份资料，读者能找到上次标注的原句。',
    '在预览内选中文字、添加批注，并用原文和前后各一行定位。支持修改、撤销与删除。',
    'PDF 扫描件的文字识别和跨端同步',
    '原句位置移动后仍能正确恢复高亮。若找到两处相同文本，列出上下文，由用户指定。',
    '用同一段文字的三个版本检验。分别移动原句、重复原句、删除原句。',
    '批注定位与版本标记',
    '选区、编辑和撤销',
  ],
  336: [
    '在跨仓需求合并前，确认每个仓的候选版本仍然对应本次审核结果。',
    '展示主仓与参与仓的基线、候选版本、检查结果和授权范围。',
    '代替用户批准合入主干',
    '任何仓发生更新后，原确认失效，并指出变化的仓与版本。',
    '准备两个仓，检查完成后只更新参与仓。核对提示给出的仓名与版本。',
    '候选快照汇总',
    '校验差异与失效提示',
  ],
  24: [
    '周五回顾时能分清已完成工作、跨周延续和需要自己判断的事项。',
    '聚合本周事件，按主工程归属。同一件待办跨多天更新时只保留一条。',
    '改动日历、发送周报',
    '总数和工程小计一致。标记完成后，待办移入已完成组。',
    '用一条跨周、一条跨工程和一条已关闭的待办检查归类。',
    '按主工程去重',
    '周报与回跳',
  ],
  68: [
    '升级组件库之前，让设计师能判断哪些页面需要手动调整。',
    '从两个已有版本中，按组件并排比较参数、交互行为和使用示例。移除的参数保留旧值和最后出现的版本。',
    '自动迁移、修改画板和发布新版本',
    '选中“只看不兼容”后，新增的可选参数自动收起，移除和类型变更继续显示。',
    '构造新增、改名、移除和类型变化各一项，交换两个版本后检查方向是否一起变化。',
    '对齐组件与参数',
    '差异阅读与筛选',
  ],
  491: [
    '让用户能从搜索结果准确回到命中的历史消息。',
    '搜索标题和正文。用稳定的消息标识定位，索引更新时保留当前选中的结果。',
    '远程检索和已删除消息恢复',
    '在目标消息前插入三条新消息后，跳转仍停在同一条消息。',
    '重建索引期间连续搜索两次，再从结果回到历史会话。',
    '消息索引',
    '锚点定位与返回',
  ],
  341: [
    '多个仓库同时巡检时，每个工程组只收到一份有用的提醒。',
    '同一巡检周期按组聚合，按阻塞、需要确认、信息提醒排序。保留原仓与需求入口。',
    '变更巡检频率',
    '同一工程组两条相同提醒合并，离线工程单列，状态未知时不得显示为正常。',
    '模拟同组、跨组与未分组工程同时收到三条提醒，并让一个仓离线。',
    '分组与去重',
    '跳转及异常提示',
  ],
  73: [
    '一次处理一批已解决的设计标注，保留撤销入口。',
    '框选已解决的标注，预览将要归档和会被忽略的条目。',
    '关闭仍在讨论中的标注',
    '未解决的标注不会被归档。撤销后恢复原来的归属与顺序。',
    '混选三条已解决和一条讨论中标注，归档再撤销。',
    '多选与校验',
    '归档记录与撤销',
  ],
  62: [
    '让设计师在离线环境下知道哪些字体可以直接用。',
    '按字体族、字重展示已安装的文件和画板引用的缺失项。',
    '自动联网下载字体',
    '断网时能列出缺失字重和受影响的画板。',
    '禁用网络后打开使用两种字重的画板，移除一种本机字体后再次检查。',
    '本机字体清点',
    '缺失提示与替代预览',
  ],
  18: [
    '让每天的简报只包含自己关注的来源。',
    '在简报中按来源筛选，保留上次选择，允许恢复全部。',
    '改写来源授权',
    '切换来源后，条数和内容同时更新，关闭再打开仍保持选择。',
    '关闭一项来源并重开，核对缺少的内容可以恢复。',
    '来源索引',
    '筛选与恢复',
  ],
  314: [
    '提交跨仓计划之前找出缺失的依赖。',
    '确认参与仓之间的引用，标出尚未达到指定版本的上游仓库。',
    '自动更新依赖版本',
    '缺失的引用给出上游仓和缺失版本，已满足的条目可展开查看。',
    '跨三个仓构造一组先后依赖，其中一项缺失。补齐后再次核对。',
    '依赖关系',
    '逐仓检查与汇总',
  ],
  452: [
    '发送附件之前，知道自己拖进来了什么。',
    '在输入框内显示文件名、大小、格式和移除入口。',
    '直接上传到远端',
    '拖入文件夹时明确提示不支持，保留已选择的文件。',
    '同时拖入两个文件与一个目录，核对条目和提示。',
    '拖入识别',
    '附件预览',
  ],
  55: [
    '使新建画板的默认底色适合当前设计任务。',
    '为新建画板选择底色，已存在的画板保持原样。',
    '批量重绘存量画板',
    '更换背景后，旧画板颜色不变。',
    '新旧画板各保留一个，比较两者导出结果。',
    '画板默认值',
    '预览与恢复',
  ],
}
const initialRequests = {
  498: '把同一类会话收进标签，允许将常用分组固定在最上面。标签可以重命名，移除标签不删除会话。',
  352: '我想看到最近回收过哪些工作树。保留仓库、分支、操作时间、失败原因和可复查的路径，避免误删尚有改动的目录。',
  28: '在一周范围内找出会议冲突。能从某个时间块直接读到会议标题、起止与参与状态。',
  81: '保存画板导出尺寸与格式的组合，下次可直接选择。修改一个预设不会覆盖其他预设。',
  504: '下班后收起普通通知，保留当面请求确认的事项。请显示下次恢复通知的时间。',
  32: '能不能直接从会议纪要里把需要我跟进的事情挑出来，保留原文位置？',
  357: '按里程碑汇总交付，能看到计划数、实际完成和延期原因。',
  510: '两扇窗口都打开时，希望把草稿带过去继续写。原窗口关闭前别丢内容。',
}
function docFor(i) {
  const d = designExamples[i.number]
  if (!d) return
  const [goal, included, excluded, check, test, first, second] = d
  const extra =
    i.number === 68
      ? '\n\n| 变更 | 呈现方式 | 是否需人工检查 |\n| --- | --- | --- |\n| 新增可选参数 | 只展示新值 | 否 |\n| 移除参数 | 保留旧值与版本 | 是 |\n| 参数类型变化 | 并排显示新旧类型 | 是 |'
      : ''
  const details =
    i.number === 482
      ? '\n\n### 原句找不到时\n\n保留旧批注和原句，标成“待重新定位”。允许用户在新版本中重新选择文字。只有明确确认后才移动批注。'
      : ''
  return `## 需求目标

${goal}

## 范围

**本次交付**　${included}

**不含**　${excluded}。${details}${extra}

## 验收标准

- **AC-1**　${check}
- **AC-2**　${first}的结果能在${second}中核对。返回上一步时保留当前选择。

## 测试期望

1. ${test}
2. 记录测试前后的可见结果，并附上能够定位差异的样例。

## 阶段拆分

### 3.1　${first}

保留原始输入以及可由下一步直接读取的结果。

### 3.2　${second}

独立对照 AC-1 和 AC-2，记录尚未通过的场景。

## 涉及仓库

${i.repos.map((v, k) => '- ' + (k ? '参与仓' : '主仓') + '　' + v).join('\n')}`
}
const models = {
  stage: [{ model: 'studio/atlas @high', use: '负责承接、拆解和验证。优先保留完整上下文。' }],
  delivery: [
    { model: 'studio/forge @high', use: '修改代码、运行场景，提交可以独立检查的交付结果。' },
    { model: 'studio/atlas @high', use: '首选不可用时，接续需要跨模块理解的复杂任务。' },
  ],
  scheduler: [{ model: 'studio/orbit @medium', use: '安排任务顺序，核对依赖和回执。' }],
  patrol: [{ model: 'studio/orbit @low', use: '定期查看运行状态，聚合同一问题的重复提醒。' }],
  subagent: [{ model: 'studio/forge @medium', use: '执行边界清楚、可以单独验收的子任务。' }],
}
const personal = `# 我的工作习惯

## 开始之前

- 先说明本次要解决的使用问题、影响范围和已有约束。
- 已经有明确结论的事情直接执行。涉及用户取舍时，给出推荐项和原因。

## 提交前

1. 说明改动前后用户能看到什么区别。
2. 将测试通过、合入主干和实际发布分开汇报。

## 复盘

同一种问题重复出现时，保留能复现的输入和结果。下一次先检查之前的改进是否仍然有效。
`
const team = {
  'xxnBot-v2': `# 桌面工作区

## 窗口与草稿

- 关闭窗口前保留未发送的内容。用户明确选择放弃时再清空。
- 多窗口同时编辑时，先核对草稿版本。切换会话后，焦点回到原来的输入位置。

## 界面验收

在窄窗口下检查按钮文字是否仍然完整。使用键盘从主导航进入详情，再返回原来的列表行。

> 记录系统版本、窗口宽度和显示缩放比例。`,
  'xxn-lite-loop': `# 协作流程

## 修改前

先看现有的命令帮助与对外约定。判断流程变化会影响哪些入口。

## 验收

用一条新需求验证正常路径，再用一条暂停的需求检查恢复操作。`,
  'xxn-personal': `# 每日简报

## 保留来源

简报中的每条结论都可以回到原始记录。共享之前先检查接收范围。`,
  xxnDesgin: `# 设计交付

## 评审

交付可点击的主流程和一组异常状态。保留字号、留白和主操作优先级。`,
}
const file = (path, text) => ({ path, ...(text ? { text, state: '有内容' } : { state: '未配置' }) })
export function withExamples(data) {
  const { repos, status } = data
  for (const i of status.issues) {
    if (i.design) i.design.text = docFor(i)
    else i.requestText = initialRequests[i.number]
  }
  const base = repos[2].config
  const lines = base.personalKeys.map((key) => ({ key, value: valueAt(base.effective, key) }))
  const prefs = serial([
    ...lines,
    ...Object.entries(models).map(([k, list]) => ({
      kind: 'model',
      key: 'models.' + k,
      value: list.map((i) => i.model + ' | ' + i.use).join('\n'),
    })),
  ])
  data.library = {
    personal: file(data.personalPath, '# 个人偏好\n' + prefs + '\n'),
    hints: file('~/.xxn-loop/hints.md', personal),
    marksKnown: true,
    waterPath: '~/.xxn-loop/state/retro-watermark.json',
  }
  repos.forEach((p, n) => {
    const root = p.path + '/.xxn-loop/'
    const values = Object.entries(p.config.sources)
      .filter(([k, v]) => v === '工程')
      .map(([key]) => ({ key, value: valueAt(p.config.effective, key) }))
    p.library = {
      project: file(root + 'preferences.yaml', serial(values)),
      team: file(root + 'hints.md', team[short(p.id)]),
      local: file(
        root + 'hints.local.md',
        n === 0
          ? '## 本机验收提醒\n\n复测附件拖放时，分别从桌面和文件管理器拖入同一文件。退出前清理临时副本。'
          : ''
      ),
    }
    p.bound = true
    p.setup = 'ready'
    for (const [key, entry] of Object.entries(p.config.models))
      entry.candidates = models[key] || (entry.source === '沿用 stage' ? models.stage : [])
  })
  if (data.scene === 'partial') {
    repos[2].bound = false
    repos[2].setup = 'repo_half_configured'
  }
  data.personalConfig = base
  data.defaults = {
    ...base.effective,
    review_limit: null,
    retro: true,
    follow: { ...base.effective.follow, readonly_probe_hints: [] },
    confirm: { ...base.effective.confirm, 承接: '开', 确认开工: '开' },
    gates: { 进入需求规划: '自动', 进入阶段交付: '停', 进入环境验证: '停', 进入上线准备: '停' },
    concurrency: {
      max_mainline_sessions: null,
      max_group_mainline_sessions: null,
      max_follow_sessions: null,
    },
  }
  return addLearning(data)
}
function addLearning(data) {
  const [bot, loop, self, design] = data.repos
  const lib = data.library
  const ref = (p, n) => p.id + '#' + n
  bot.mark = { high: 458, pending: [452], at: '2026-12-12T16:15:00+08:00' }
  loop.mark = { high: 314, pending: [], at: '2026-12-18T14:40:00+08:00' }
  design.mark = { high: 49, pending: [], at: '2026-12-09T10:30:00+08:00' }
  const rows = [
    [
      'F-07',
      '12-23',
      '流程/方法论',
      ref(bot, 491),
      '独立验收',
      '重建索引后，验收仍能碰到跳转偏移。两轮反馈都只写了“定位有误”，没留下重建前后的消息编号。下一轮要保留可对照的输入和预期位置。',
    ],
    [
      'F-06',
      '12-22',
      '工程/引擎',
      ref(loop, 341),
      '巡检',
      '同一个跨仓事项在两个工程组里分别提醒。点开才发现是同一条需求，希望在汇总时直接看到主仓和关联组。',
    ],
    [
      'F-05',
      '12-20',
      '个人/配置',
      null,
      '偏好',
      '调整个人审稿上限后，有的工程还是原来的轮数。需要区分哪些工程明确设过，哪些工程跟着个人值走。',
    ],
    [
      'F-04',
      '12-18',
      '流程/方法论',
      ref(loop, 314),
      '验收',
      '跨仓依赖通过后，参与仓又有一次提交。原验收依据里只有分支名，没法判断新提交是否已覆盖。',
    ],
    [
      'F-03',
      '12-16',
      '工程/引擎',
      ref(bot, 452),
      '交付',
      '附件和文件夹一起拖入时，只提示“暂不支持”，看不出是哪个文件失败。先保留能加入的文件，同时列出被跳过的项。',
    ],
  ].map(([id, d, dimension, link, stage, text]) => ({
    id,
    date: '2026-' + d,
    dimension,
    refs: link ? [link] : [],
    stage,
    text,
    raw: `- 2026-${d} [${dimension}] ${link || '全局'} · ${stage}　${text}`,
    count: 1,
  }))
  lib.notes = {
    rows,
    file: file('~/.xxn-loop/state/retro-notes.md', '# 摩擦记录\n\n' + rows.map((n) => n.raw).join('\n\n')),
  }
  const report = {
    title: '跨仓交付与验收复盘',
    plan: 'sample-12',
    refs: [ref(loop, 314), ref(bot, 452)],
    problem:
      '检查完成后，参与仓发生变化。只记录“检查通过”，很难判断上次结论是否仍适用于现在的版本。另一个反复出现的问题是，批量操作失败时没有指明具体对象。',
    experiment: {
      metric: '需要再次确认版本的次数',
      success_criteria: '接下来 3 次跨仓交付都能从验收记录直接定位对应版本。',
      rollback_criteria: '若补充信息让日常单仓交付也必须重复填报，先撤回强制要求。',
    },
    items: [
      {
        id: 'R1',
        title: '合入前重新核对各仓版本',
        cause: '验收证据不完整',
        dest: 'Loop',
        layer: '工程结构与校验',
        method: 'issue',
        proposal: '合入前同时展示主仓和参与仓的候选版本。任何一个版本发生变化，本次确认应失效。',
        evidence: ['跨仓依赖关系校验完成后，参与仓又产生一次新提交。', '原检查记录只有分支名。'],
        targetRef: ref(loop, 336),
        note: 'F-04',
      },
      {
        id: 'R2',
        title: '批量拖入按文件反馈结果',
        cause: '异常提示不充分',
        dest: '工程',
        layer: '交互与异常处理',
        method: 'issue',
        proposal: '文件和目录一起拖入时，分别呈现已添加和跳过的项目。',
        evidence: ['在同一次拖入操作中，支持的文件和不支持的目录共用了一条提示。'],
        verified: '复测两个文件和一个目录混合拖入。两个文件均保留，目录列在“已跳过”中。',
        note: 'F-03',
      },
      {
        id: 'R3',
        title: '交付记录保留复现样例',
        cause: '验收时需要重新准备输入',
        dest: '工程',
        layer: '团队提示',
        method: 'hint',
        proposal: '把最小复现样例和关键预期写进验收记录。下次重验可直接复用。',
        evidence: ['两次验收都重新准备了输入文件，无法确认条件是否相同。'],
        confirmed: '团队已同意试用，下一轮交付检查效果。',
      },
      {
        id: 'R4',
        title: '评估是否保留批量操作回放',
        cause: '问题难以复现',
        dest: '工程',
        layer: '工程结构与校验',
        method: 'issue',
        proposal: '先统计同类异常再次出现的次数，再决定是否投入回放功能。',
        evidence: ['目前只有一次可核实的混合拖入异常。'],
      },
    ],
  }
  report.file = file(
    '~/.xxn-loop/state/retro-sample-report.md',
    '# ' +
      report.title +
      '\n\n## 主要发现\n\n' +
      report.problem +
      '\n\n## 来源需求\n\n' +
      report.refs.join('、') +
      '\n\n## 建议\n\n' +
      report.items
        .map((item) => `### ${item.id}　${item.title}\n\n${item.proposal}\n\n${item.evidence.join('\n')}`)
        .join('\n\n') +
      '\n\n## 下次验证\n\n' +
      report.experiment.success_criteria
  )
  lib.reports = [report]
  const i = data.status.issues.find((i) => i.issue === ref(loop, 314))
  if (i)
    i.review = {
      result: '本次校验覆盖了提交时的版本。参与仓更新后需要重新核对依据。',
      evidence: '完成验收后出现新的参与仓提交，本次验收未包含该提交。',
      next: '合入前重新检查每个仓的候选版本。',
      ref: ref(loop, 336),
    }
  return data
}

// Shared by the workbench, design index, and generated handoff document.
import { slots, listOf, confirmNames, gateNames } from '../prototype/model.js'
export const flow = '确认与流程',
  limits = '并发与巡检',
  infra = '工程与轨道',
  models = '角色模型',
  follow = '群跟进'
export const tabs = ['总览', models, flow, limits, follow, infra, '文件与覆盖', '提示词']
const item = (tab, key, label, kind, help = '', opts = {}) => ({ tab, key, label, kind, help, ...opts })
const num = (tab, key, label, unit, min = 1, max = null, opts = {}) =>
  item(tab, key, label, 'number', '', { unit, min, max, ...opts })
export const mainLimit = 'concurrency.max_mainline_sessions',
  groupLimit = 'concurrency.max_group_mainline_sessions'
const confHelp = [
  '承接范围、风险与可行性',
  '同时确认设计与测试期望',
  '确认后再开工',
  '交付分支合入需求基线前确认',
  '始终由用户确认，本项不可关闭',
]
export const configItems = [
  ...confirmNames.map((s, k) =>
    item(flow, 'confirm.' + s, s, ['开', '关'], confHelp[k], { lock: k === 4, group: '确认节点' })
  ),
  ...gateNames.map((s, k) => item(flow, 'gates.' + s, s, ['自动', '停'], '', { group: '阶段入口' })),
  num(flow, 'review_limit', '每单元审稿上限', '轮', 1, null, {
    nullable: true,
    nil: '沿用路线',
    group: '质量与收尾',
  }),
  item(flow, 'prod_verify', '上线后验证', 'bool', '仅决定是否安排上线后的验证', { group: '质量与收尾' }),
  item(flow, 'retro', '收尾复盘', 'bool', '收尾后进入阶段 6 采集与分析', { group: '质量与收尾' }),
  ...[
    [mainLimit, '全机主线会话', '所有工程共享'],
    [groupLimit, '单组主线会话', '同时约束未分组单仓，共享仓受每个所属组约束'],
    ['concurrency.max_follow_sessions', '全机跟进会话', '独立于主线会话计数'],
  ].map(([k, l, help]) =>
    num(limits, k, l, '个', 1, null, { only: '个人', nullable: true, help, group: '并发上限' })
  ),
  ...[
    ['interval_minutes', '巡检间隔', '分钟', 5, 120],
    ['stale_minutes', '未更新提醒', '分钟'],
    ['bell_reminder_minutes', '门铃提醒', '分钟'],
    ['user_wait_reminder_hours', '等用户确认提醒', '小时'],
    ['grace_seconds', '会话启动宽限', '秒', 0],
    ['ci_pending_grace_seconds', 'CI 首报宽限', '秒', 0, 3600],
    ['max_turns', '会话轮数提醒', '轮'],
    ['context_pct', '管理会话上下文阈值', '%', 1, 100],
    ['unit_context_pct', '单元会话上下文阈值', '%', 1, 100],
  ].map(([k, label, unit, min = 1, max = null]) =>
    num(limits, 'patrol.' + k, label, unit, min, max, {
      nullable: k === 'unit_context_pct',
      nil: '未设置',
      group: '巡检与提醒',
    })
  ),
  item(follow, 'follow.mode', '默认执行方式', ['native', 'external'],
    '下次开始跟进生效。在途任务保持原方式。选择外部托管前请先接入宿主。', { only: '个人', group: '跟进时段' }),
  num(follow, 'follow.poll_interval_minutes', '轮询间隔偏好', '分钟', 1, null, {
    group: '跟进时段',
    help: '实际间隔先看最新跟进开始记录，再看需求路线，均未指定时为 15 分钟。',
  }),
  item(follow, 'follow.work_hours', '工作时段', 'hours', '24 小时制，当天起止时间', { group: '跟进时段' }),
  item(follow, 'follow.workdays_only', '仅工作日', 'bool', '', { group: '跟进时段' }),
  item(
    follow,
    'follow.readonly_probe_hints',
    '只读探测提示',
    'texts',
    '写给跟进会话的观察要点。每条保留完整文字，空列表表示不追加提示。',
    { group: '跟进提示' }
  ),
  ...listOf(slots).map(([k, t]) =>
    item(models, 'models.' + k, t, 'model', '', {
      only: '个人',
      group:
        k === 'subagent'
          ? '内环子代理'
          : ['stage', 'intake', 'planning', 'delivery', 'verification', 'release'].includes(k)
          ? '阶段会话'
          : '独立角色',
    })
  ),
  ...[
    ['allow_offline', '允许离线跳过', 'allowOffline', '仅影响全局查询，显式查询离线目标仍会报错。'],
    ['allow_no_ci', '无检查时允许合并', 'allowNoCi', '仅限无保护、无必需检查且确实没有任何检查结果的分支。'],
    ['allow_mainline_merge', '允许代合主干', 'allowMerge', '还需本次授权、目标快照一致且通过门禁。'],
  ].map(([k, label, prop, help]) =>
    item(infra, k, label, 'bool', help, { prop, only: '登记', group: '仓库策略' })
  ),
  item(infra, 'default_track', '默认轨道', 'track', '可选已登记的轨道。', {
    prop: 'track',
    only: '登记',
    group: '分支轨道',
  }),
]

export const tabKeys = {
  确认与流程: 'rules',
  并发与巡检: 'limits',
  文件与覆盖: 'files',
  群跟进: 'follow',
  角色模型: 'roles',
  工程与轨道: 'tracks',
}
export function constraint(f) {
  if (f.lock) return '锁定开启'
  if (f.kind === 'number')
    return (
      (f.max != null ? f.min + ' 至 ' + f.max : '≥ ' + f.min) + ' ' + f.unit + (f.nullable ? '，可留空' : '')
    )
  if (Array.isArray(f.kind)) return f.kind.join(' / ')
  return (
    {
      texts: '非空文字列表，允许空列表',
      model: '候选顺序与回退',
      track: '已登记的轨道',
      bool: '开 / 关',
      hours: '同日时段',
    }[f.kind] || f.kind
  )
}

const methodNames = {
  common: '共同约定',
  partner: '搭档',
  intake: '承接',
  planning: '规划',
  delivery: '交付',
  verification: '环境验证',
  release: '上线准备',
  fix: '修复',
  ruling: '裁决',
  scheduler: '调度',
  patrol: '巡检',
  follow: '群跟进',
  retro: '复盘',
}
const templates = {
  design: '需求设计',
  plan: '推进路线',
  confirm: '确认答复',
  brief: '任务简报',
  receipt: '工作回执',
  ruling: '独立裁决',
  bell: '交接门铃',
  retro: '复盘报告',
  follow: '群回复',
}
export const catalog = {
  接入与检查: [
    ['本机体检', 'loop doctor --format text', '检查平台工具、登录状态、主检出与守门环境。'],
    ['接入新工程', 'loop init --dry-run --json', '从目标仓库预览登记与待补问题，确认后再写入。', '预览'],
    ['下一步向导', 'loop help --json', '结合当前状态查看确认事项、环境建议与角色唤醒信号。'],
    ['守门脚本', 'loop guard --print-hook-paths', '查看本机脚本路径，按实际客户端选择退出码或决策协议。'],
    ['配置校验', 'loop config check --repo-dir . --json', '在目标工程核对实际生效值和覆盖冲突。'],
    ['生效配置全文', 'loop config show --json', '仅在本机查看，可能包含私有提示和具体候选标识。'],
    ['档位预设', 'loop config plan-defaults --json', '核对直行、定型与实证三档的默认值。'],
    ...['personal', 'repo', 'json'].map((v, k) => [
      ['个人偏好', '工程偏好', '基础设施'][k] + '模板',
      'loop config template --scope ' + v,
      '查看标准结构与允许的字段。',
    ]),
  ],
  需求与规划: [
    ['当前负责人需求', 'loop status --json', '默认查询所有登记仓库的未结束需求。'],
    ['包含历史', 'loop status --include-ended --json', '包含已结束需求，完成、暂停收尾和放弃分开统计。'],
    ['建单与承接', 'loop new --help', '搭档在登记主检出建单，随单记录初次承接。', '会写入'],
    ['补充承接记录', 'loop record intake --help', '由搭档补充需求的范围、风险与可行性判断。', '会写入'],
    ['记录路线', 'loop record plan --help', '按档位或显式规则记录阶段、任务和完成条件。', '会写入'],
    ['更新需求设计', 'loop design --help', '更新后有可能需要重新确认设计与测试期望。', '会写入'],
    [
      '开工、暂停与恢复',
      'loop record run --help',
      '使用包含开关状态的文件。恢复后核对可续接的原会话。',
      '会写入',
    ],
    ['调度记录提问', 'loop record ask --help', '由调度根据对应动作及裁决记录代记提问。', '会写入'],
    ['确认提问', 'loop record confirm --help', '核对提问版本、选项和范围。代合需要另行授权。', '会写入'],
    ['重新提问', 'loop reask --help', '重问被拒的入口卡点或需要重新确认的主干合并。', '会写入'],
    ['申请降档', 'loop ask-downgrade --help', '降档需明确说明影响，等待确认后才改变路线。', '会写入'],
    ['记录问题', 'loop record problem --help', '由搭档跟踪问题、处理意见和复测状态。', '会写入'],
    ['设计校验', 'loop design-check --help', '离线核对设计文档结构与测试期望。', '用法'],
    ['转换外部设计', 'loop design-convert --help', '从已有说明转换成设计结构，指定输出会生成文件。', '用法'],
    ['拆分长设计', 'loop design-split --help', '主单保留关键摘要，详细内容放在配套文档。', '用法'],
  ],
  调度与交付: [
    ['待执行动作', 'loop next --json', '核对调度候选与等待原因。空闲时仍可能在等用户。'],
    ['定位工作目录', 'loop where --help', '按完整单号查询工作目录、角色与未停简报。', '用法'],
    ['生成简报', 'loop brief --help', '调度按动作写入简报，准备交付或修复基线。', '会写入'],
    ['认领、加入与释放', 'loop claim --help', '区分独立工作树认领、非代码轻量认领与多仓加入。', '会写入'],
    ['受控创建 PR', 'loop pr create --help', '仅交付与修复会话，基于对应简报创建或复用。', '会写入'],
    ['验收与回执', 'loop receipt --help', '附上逐轮非作者验收结果、阻塞项及证据。', '会写入'],
    ['提交裁决', 'loop ruling --help', '由独立裁决会话给出结论与下一步。', '会写入'],
    ['交接门铃', 'loop record bell --help', '调度记录交接信号并复核单元回执。', '会写入'],
    ['停会与工作树回收', 'loop stop --help', '调度核对停会动作。有未提交内容时保留现场。', '会写入'],
    [
      '基线、联调与主干',
      'loop merge --help',
      '区分需求基线、单向联调和主干合并。主干要求精确版本、确认和检查证据。',
      '会写入',
    ],
    ['收尾与关闭', 'loop close --help', '核对结果是完成、暂停还是放弃。已关闭不代表已上线。', '会写入'],
  ],
  巡检与恢复: [
    ['记录巡检结论', 'loop record patrol --help', '由巡检角色记录本次发现、处置与交接。', '会写入'],
    [
      '巡检预览',
      'loop patrol --dry-run --json',
      '查看异常与巡检能力。传输缓存可能更新，未开启写冷却记录的预筛。',
      '预览',
    ],
    [
      '巡检预筛与接管',
      'loop patrol --help',
      '了解预筛能力、宽限期和接管规则。预筛会维护本机冷却状态。',
      '用法',
    ],
    ['双向对账', 'loop reconcile --json', '核对写日志、正文、会话、基线与工作树，先确认差异原因。'],
    ['同步与补账', 'loop sync --help', '同步标签或按凭据补账，核对写入方向与目标后再操作。', '会写入'],
    ['作废记录', 'loop void --help', '核对记录引用与影响范围，保留作废原因。', '会写入'],
    ['阻塞向导', 'loop help --topic stuck --json', '按提问、会话、环境或证据异常查找恢复建议。'],
  ],
  群跟进: [
    [
      '跟进与停跟',
      'loop record follow --help',
      '绑定目标群、切换跟进状态或记录摘要。停跟不清除高优承诺。',
      '会写入',
    ],
    ['跟进游标', 'loop follow cursor --help', '按需求与群查看进度、高优承诺。保存游标会写本机。', '用法'],
    ['读取增量', 'loop follow poll --help', '读取群增量消息，按需记录空页游标。', '用法'],
    ['回复预检', 'loop follow check-reply --help', '在发送前核对回复正文与场景。', '用法'],
    ['受控发送', 'loop follow send --help', '仅限已授权的绑定群，须由跟进会话先预检。', '会发送'],
    ['核对群内截图', 'loop follow fetch-media --help', '只读获取与需求相关的群内图片。', '用法'],
  ],
  复盘与笔记: [
    ['复盘统计', 'loop retro metrics --all-ended --json', '包含已结束的需求。数据缺失时按未提供处理。'],
    [
      '增量复盘',
      'loop retro metrics --all-ended --since-watermark --json',
      '按各仓处理水位增量读取，兼顾未结的低号需求。',
    ],
    ['盘点便签', 'loop retro notes --json', '在本机盘点未闭合记录，不更改原稿。'],
    [
      '整理便签与水位',
      'loop retro notes --help',
      '先逐项核对处理、转单或不处理的选择。应用和设置水位会写入。',
      '用法',
    ],
    ['复盘校验', 'loop retro validate --help', '核对复盘文档的完整度。', '用法'],
    ['出仓脱敏检查', 'loop retro redact --help', '发送或转存前覆盖每个来源，零命中后仍要逐字过目。', '用法'],
    ['复盘行动', 'loop retro apply --help', '先按计划预览，再逐项确认审批。', '会写入'],
  ],
  模板与方法: [
    ...Object.entries(templates).map(([key, t]) => [
      t + '模板',
      'loop template ' + key,
      '查看标准结构。填写后，可按本命令的帮助核对可选校验参数。',
    ]),
    ...Object.entries(methodNames).map(([key, t]) => [
      t + '方法',
      'loop help --method ' + key,
      '阅读随包方法论。需要同时核对有效覆盖时再查看完整组合内容。',
    ]),
    ['辅助技能', 'loop help --skills --json', '按本机安装情况查看有效辅助技能与文件位置。'],
  ],
  版本与安装: [
    ['当前版本', 'loop --version', '读取本机命令行版本。'],
    ['检查更新', 'loop-install --check --no-cache', '联网检查最新版本和技能漂移，不更新本机缓存。'],
    ['离线更新日志', 'loop-install --changelog --offline', '读取当前安装包的发布说明。'],
    ['安装预览', 'loop-install --dry-run', '核对技能目录和拟执行的登记变更。', '预览'],
    [
      '升级预览',
      'loop-install --upgrade --dry-run',
      '查看更新计划。自举仓有在途活动时不进行原地升级。',
      '预览',
    ],
  ],
}
export const retired = [
  {
    cmd: 'loop ask',
    name: '调度记录提问',
    why: '待用户裁决的事项由调度根据裁决记录代记，工作和裁决会话无法直接发起。',
  },
  {
    cmd: 'loop problem',
    name: '记录问题',
    why: '搭档可以记录问题。阶段 4 的工作会话应在回执的 problems 列表里一次提交。',
  },
]
export const replacementFor = (q) =>
  retired.find((x) => q.trim().toLowerCase().replace(/\s+/g, ' ').split(' ').slice(0, 2).join(' ') === x.cmd)
export const isReplacement = (c, old) =>
  c.name === old.name || (old.cmd === 'loop problem' && c.cmd.startsWith('loop receipt '))
const helpRoute = (cmd) =>
  'tools/' +
  cmd
    .toLowerCase()
    .replace(/^loop /, '')
    .replace(/ --help$/, '')
    .replace(/[^a-z0-9._]+/g, '-')
    .replace(/^-|-$/g, '')
export const commands = Object.entries(catalog).flatMap(([category, cs]) =>
  cs.map(([name, cmd, desc, kind = '只读']) => ({ name, cmd, desc, kind, category, route: helpRoute(cmd) }))
)

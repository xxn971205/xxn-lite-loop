import { walks, tasks, countResults, reviewText } from './scenarios.js'
import { waterRows } from '../../workbench/retrospective.js'
import {
  modelAfter,
  stageOverrides,
  namesFor,
  roleSource,
  personalContext,
  draftKey,
  baseStages,
} from '../../workbench/scope.js'
import { CopyText } from '../../workbench/reader.jsx'
import { render } from '../vendor/preact.mjs'
import tokens from '../tokens.json'
import {
  h,
  Fragment,
  I,
  IconButton,
  Logo,
  ProjectMark,
  Button,
  ButtonSelect,
  Segments,
  Dialog,
  DialogTitle,
  Note,
  Empty,
  Code,
  Row,
  Pill,
  useEffect,
  useLayoutEffect,
  useState,
  useRef,
} from '../../workbench/ui.jsx'
import { demoState, scenes } from './demo.js'
import { examples } from '../../workbench/lookup.js'
import {
  short,
  bucket,
  buckets,
  tag,
  attention,
  scoped,
  titleFor,
  unitName,
  includes,
  completed,
  action,
  slots,
} from './model.js'
import { Track, State, Donut } from '../../workbench/board.jsx'
import {
  configItems,
  commands,
  catalog,
  tabKeys,
  constraint,
  retired,
  replacementFor,
  isReplacement,
} from '../../workbench/capabilities.js'
const sample = demoState(),
  base = scoped(sample, '*')
const nav = [
  ['desk', '工作台总览', 'home', Intro],
  ['paths', '导航与任务', 'panel', Flow],
  ['states', '需求与证据', 'stack', States],
  ['config', '配置与覆盖', 'tune', Config],
  ['retro', '复盘与改进', 'chart', ReviewGuide],
  ['layout', '布局与平台', 'monitor', Layout],
  ['visual', '颜色与文字', 'grid', Visual],
  ['control', '组件与操作', 'settings', Control],
  ['index', '能力索引', 'book', Index],
  ['check', '验收清单', 'review', Checks],
]
const links = [
  ['home', '工作台', 'home', '需求分布 · 近期变化'],
  ['inbox', '待我处理', 'inbox', '确认 · 阻塞 · 对账'],
  ['issues', '需求池', 'stack', '列表 · 看板 · 连读设计'],
  ['runtime', '运行与巡检', 'run', '会话 · 排队 · 巡检 · 跟进'],
  ['retro', '复盘中心', 'chart', '待盘点 · 摩擦 · 复盘报告 · 改进'],
  ['repos', '工程管理', 'folder', '绑定 · 初始化 · 工程组'],
  ['settings', '配置中心', 'tune', '模型 · 流程 · 巡检 · 偏好原文'],
  ['tools', '工具与帮助', 'book', '命令 · 检查 · 恢复'],
]
const windows = /win/i.test(navigator.userAgentData?.platform || navigator.platform)
const dst = (k) => '工作台.html' + (k ? '#' + k : '')
function Open({ to = '', children, main = false }) {
  return (
    <a href={dst(to)} class={'ref-open ' + (main ? 'btn primary' : 'line')} target="_blank" rel="noopener">
      {children || '打开原型'}
      <I n="arrow" size={15} />
    </a>
  )
}
function Block({ title, sub, action, children, cl = '' }) {
  return (
    <section class={'ref-block ' + cl}>
      <div class="between wrap">
        <h2>{title}</h2>
        {action}
      </div>
      {sub && <p>{sub}</p>}
      {children}
    </section>
  )
}
function GridTable({ cols, rows }) {
  return (
    <div class="ref-table">
      <table>
        <thead>
          <tr>
            {cols.map((k) => (
              <th>{k}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr>
              {row.map((v) => (
                <td>{v}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
function Tile({ icon, title, children }) {
  return (
    <div class="principle">
      <I n={icon} size={21} />
      <h3>{title}</h3>
      <p>{children}</p>
    </div>
  )
}
const sceneStates = scenes.map(([id, label]) => {
  const { live, todo, repos, offline, missing, uncovered } = scoped(
    id === 'daily' ? sample : demoState(id),
    '*'
  )
  const gaps = new Set([...offline, ...missing, ...uncovered]).size
  return { id, label, live: live.length, todo: todo.length, total: repos.length, ready: repos.length - gaps }
})
function Intro() {
  const [selected, pick] = useState('active')
  const chosen = base.live.filter((i) => selected === 'all' || bucket(i) === selected)
  return (
    <>
      <div class="live-board box">
        <div class="live-caption between wrap">
          <span class="line">
            <b>全部需求 {base.issues.length}</b>
            <a href={dst('issues/ended')} target="_blank" rel="noopener">
              已结束 {base.issues.length - base.live.length}
            </a>
          </span>
          <Open to="repos/work">{base.repos.length} 个示例工程</Open>
        </div>
        <div class="live-two">
          <Donut onChoose={pick} selected={selected} list={base.live} />
          <div class="live-side" aria-live="polite">
            <div class="between">
              <h3>
                {selected === 'all' ? '未结束' : buckets[selected]} <span class="count">{chosen.length}</span>
              </h3>
              <Open to={'issues/' + selected}>需求池</Open>
            </div>
            <div class="ref-live-list">
              {chosen.slice(0, 3).map((row) => (
                <a key={row.issue} href={dst('issues/detail/' + row.number)} target="_blank" rel="noopener">
                  <ProjectMark id={row.repo} size={24} />
                  <span class="grow">
                    <b class="clip">{row.title}</b>
                    <small class="clip">
                      {titleFor(row)}
                      {unitName(row) ? ' · ' + unitName(row) : ''}
                    </small>
                  </span>
                  <State i={row} />
                </a>
              ))}
            </div>
          </div>
        </div>
      </div>
      <Block title="示例场景">
        <div class="case-board">
          <div class="case-entry case-head">
            <span>工作台</span>
            <span>工程覆盖</span>
            <span>未结束</span>
            <span>待我处理</span>
            <span />
          </div>
          {sceneStates.map(({ id, label, live, todo, total, ready }) => (
            <a class="case-entry" key={id} href={dst('scene/' + id)} target="_blank" rel="noopener">
              <span class="line">
                <I
                  n={
                    { daily: 'grid', single: 'file', partial: 'cloud', planned: 'calendar', idle: 'chart' }[
                      id
                    ]
                  }
                  size={17}
                />
                <b>{label}</b>
              </span>
              <span class={ready !== total ? 'tinted amber' : ''}>
                {ready} / {total}
              </span>
              <span>{ready < total ? '已知 ' + live : live}</span>
              <span class={todo ? 'tinted blue' : ''}>{ready < total ? '已知 ' + todo : todo}</span>
              <I n="upRight" size={15} />
            </a>
          ))}
        </div>
      </Block>
    </>
  )
}
function Flow() {
  const paths = [
    [
      '换一个交付模型',
      '配置中心',
      '角色模型',
      '调整模型',
      'settings/model-preview',
      sample.personalConfig.models.delivery.candidates.map((c) => c.model).join('　→　'),
    ],
    [
      '改完会影响同事吗',
      '配置中心',
      '审稿上限',
      '修改范围',
      'settings/review-preview',
      '个人偏好只影响本机。其他人采用共享的工程文件后，工程偏好才会对他们生效。',
    ],
    [
      '团队提示写了什么',
      '配置中心',
      '提示词 Hints',
      'xxnBot-v2 · 团队',
      'settings/team-hints',
      base.repos[0].library.team.text.split('- ')[1].trim(),
    ],
    [
      '读某个需求的设计',
      '需求池',
      '连读设计',
      '专注阅读',
      'issues/total/read',
      'xxnBot-v2 #482　文件预览与划词批注',
    ],
    [
      '哪个工程还要复盘',
      '复盘中心',
      '待盘点',
      '查看候选',
      'retro/queue',
      'xxnBot-v2　#452 低号补结　·　xxn-personal 首次盘点',
    ],
    [
      '上次的问题解决了吗',
      '复盘中心',
      '摩擦记录',
      '关联改进',
      'retro/friction',
      sample.library.notes.rows[0].text.split('。')[0] + '。',
    ],
    [
      '哪些已经规划了',
      '需求池',
      '未开工',
      '已规划',
      'issues/planned',
      base.live
        .filter((i) => bucket(i) === 'planned')
        .slice(0, 2)
        .map((i) => titleFor(i))
        .join('　·　'),
    ],
    ['这次要我决定什么', '待我处理', '确认合并', '验收与合并', 'issues/evidence/336', base.live[1].next],
    [
      '这个工程为什么停下来',
      '运行与巡检',
      '调度与排队',
      '等待事项',
      'runtime/queue',
      'xxnBot-v2 #491　审稿已达上限',
    ],
    [
      '巡检间隔在哪改',
      '全局搜索',
      '输入「巡检间隔」',
      '选择层级并预览',
      'lookup/interval',
      'patrol.interval_minutes',
    ],
    [
      '想看一个工程组',
      '工程管理',
      '工程组',
      '主线占用',
      'repos/groups',
      sample.repos.flatMap((p) => p.groups).join('　·　'),
    ],
    [
      '上次做完了什么',
      '复盘中心',
      '交付记录',
      '验收与合并',
      'retro/results',
      base.issues
        .filter((i) => bucket(i) === 'ended')
        .map((i) => '#' + i.number)
        .join('　·　'),
    ],
  ]
  const [idx, set] = useState(0),
    p = paths[idx]
  const groups = [
    ['调整配置', [0, 1, 2, 9]],
    ['查进展与待办', [3, 6, 7, 10]],
    ['运行与复盘', [8, 4, 5, 11]],
  ]
  const [active, choose] = useState(0)
  return (
    <>
      <div class="wrap">
        <Segments
          label="任务路径"
          values={groups.map(([t], i) => [i, t])}
          value={active}
          onChange={(n) => {
            choose(n)
            set(groups[n][1][0])
          }}
        />
      </div>
      <div class="ref-path box">
        <div class="path-list">
          {groups[active][1].map((i) => (
            <button key={i} aria-pressed={i === idx} onClick={() => set(i)}>
              {paths[i][0]}
              <I n="right" size={14} />
            </button>
          ))}
        </div>
        <div class="path-body" aria-live="polite">
          <div class="path-route">
            {p.slice(1, 4).map((s, i) => (
              <Fragment key={s}>
                {i > 0 && <I n="right" size={16} />}
                <b>{s}</b>
              </Fragment>
            ))}
          </div>
          <p>{p[5]}</p>
          <Open to={p[4]}>
            {
              [
                '调整阶段交付模型',
                '查看修改范围',
                '阅读团队提示',
                '连读设计',
                '查看待盘点',
                '查看摩擦记录',
                '查看已规划',
                '核对合并证据',
                '查看调度与排队',
                '查看搜索结果',
                '查看工程组',
                '查看交付记录',
              ][idx]
            }
          </Open>
        </div>
      </div>
      <Block title="主导航">
        <div class="ref-links">
          {links.map(([k, t, icon, body]) => (
            <a href={dst(k)} target="_blank" rel="noopener">
              <I n={icon} size={20} />
              <b>{t}</b>
              <span>{body}</span>
              <I n="arrow" size={15} />
            </a>
          ))}
        </div>
      </Block>
      <Block title="全局搜索">
        <GridTable
          cols={['输入', '返回什么', '交互示例']}
          rows={examples.map(([k, title, what]) => [title, what, <Open to={'lookup/' + k}>查看结果</Open>])}
        />
      </Block>
      <Block title="范围与返回">
        <GridTable
          cols={['动作', '保留什么', '重新计算什么']}
          rows={[
            ['从侧栏切换功能', '当前工程或工程组，窗口草稿', '启用新页面默认视图，清空原返回路径'],
            [
              '沿内容链接进入下一页',
              '记录原范围、筛选、滚动位置与详情标签',
              '用标题旁的返回箭头或 Esc 逐层回到来处',
            ],
            [
              '切换范围',
              '当前功能、列表或看板、需求分类或配置标签',
              '清除局部搜索，以需求主仓为边界，跨仓需求只计一次',
            ],
            ['关闭详情', '当前筛选、原列表位置、暂存回复', '焦点回到打开详情的控件'],
            ['切换数据源', '主题、密度和平台偏好', '有草稿时提示，明确放弃后重置范围和窗口内容'],
          ]}
        />
      </Block>
    </>
  )
}

function States() {
  const [pos, set] = useState(0),
    active = base.live[0]
  const uncertain = {
    ...active,
    active_sessions: active.active_sessions.map((s) => ({ ...s, host_state: 'unknown' })),
  }
  const examples = [
    ['执行中', active, active.next],
    ['待确认', base.live[1], base.live[1].next],
    ['受阻', base.live[4], action(base.live[4])[3]],
    ['待合基线', base.live[6], base.live[6].next],
    [
      '未开工',
      base.live[7],
      base.live[7].plan.tier + '路线　·　每单元审稿上限 ' + base.live[7].plan.review_limit + ' 轮',
    ],
    ['状态未知', uncertain, 'Loop 记录为运行中，未采集到会话状态。'],
    ['已结束', base.issues.at(-1), '收尾结果　·　放弃'],
  ]
  const [, i, desc] = examples[pos]
  return (
    <>
      <div class="sandbox box">
        <div class="ref-chipline">
          {examples.map(([s], n) => (
            <button aria-pressed={pos === n} onClick={() => set(n)}>
              {s}
            </button>
          ))}
        </div>
        <div class="state-sample" aria-live="polite">
          <div class="state-ident">
            <ProjectMark id={i.repo} size={36} />
            <div>
              <b>{i.title}</b>
              <small>{titleFor(i)}</small>
            </div>
          </div>
          <div>
            <small>当前阶段</small>
            <b>{unitName(i) || (bucket(i) === 'ended' ? '已结束' : '待开工')}</b>
          </div>
          <div>
            <small>完成阶段</small>
            <Track i={i} />
          </div>
          <State i={i} />
        </div>
        <div class="ref-say route-foot">
          <span>{desc}</span>
          <Open to={i === uncertain ? 'scene/single' : 'issues/detail/' + i.number}>
            {i === uncertain ? '查看单项场景' : '需求详情'}
          </Open>
        </div>
      </div>
      <Block title="状态与计数" action={<Open to="issues">需求池</Open>}>
        <GridTable
          cols={['显示', '判定依据', '去向']}
          rows={[
            [
              <Pill tone="blue" icon="progress">
                推进中
              </Pill>,
              '已开工且尚未结束，包含等待、阻塞、收尾或复盘中的需求。',
              '进展、调度与待办',
            ],
            [
              <Pill tone="violet" icon="calendar">
                已规划
              </Pill>,
              '尚未开工，已经记录推进路线。',
              '详情中核对开工条件',
            ],
            [
              <Pill tone="teal" icon="dot">
                待规划
              </Pill>,
              '尚未开工，未记录推进路线。',
              '先明确目标与验收范围',
            ],
            [
              <Pill tone="muted" icon="pause">
                已暂停
              </Pill>,
              '明确停工，需求仍未结束。和“暂停收尾”分开。',
              '核对恢复条件',
            ],
            [
              <Pill tone="red" icon="alert">
                外部关闭
              </Pill>,
              '平台关闭，Loop 尚未完成收尾。仅有记录时显示这一类。',
              '核对平台与台账',
            ],
            [
              <Pill tone="muted" icon="ok">
                已结束
              </Pill>,
              '完成、放弃或暂停收尾。只在已读历史内计数。',
              '需求池、复盘中心',
            ],
            [
              <Pill tone="muted" icon="edit">
                本地草稿
              </Pill>,
              '只存在于当前窗口，不影响任何真实统计。',
              '编辑、复制或移除',
            ],
            [
              <Pill tone="amber" icon="inbox">
                待我处理
              </Pill>,
              '未答提问、等用户、受阻或外部关闭。按需求去重。',
              '包含在原分类中',
            ],
          ]}
        />
      </Block>
      <Block title="需求详情" action={<Open to="issues/design/482">示例设计</Open>}>
        <GridTable
          cols={['用户要找的内容', '默认呈现', '不足时怎么做']}
          rows={[
            [
              '发生了什么',
              '详情先给当前任务、下一步和推进路线。按阶段数画段条，不换算成时间百分比。',
              '阶段缺失显示未提供。核对当前单元、尝试次数和会话后再给在跑结论。',
            ],
            [
              '当时怎么设计',
              '按原始标题生成章节。允许切换阅读和原文、在正文查找、逐处跳转、复制和专注阅读。',
              '仅接受与设计记录匹配的正文。版本不符提示差异。无设计的在办需求可显示需求单原文。',
            ],
            [
              '与当前配置有什么不同',
              '审稿上限与本单复盘取自已记录路线。可按原档位试算当前偏好。',
              '历史未提供的值不推算。配置候选与会话真实调用分别说明。',
            ],
            [
              '为什么需要我决定',
              '列出每个问题、理由、建议与证据。合并冲突优先于旧合并问题。',
              '回复按需求与问题暂存，切换时不串用。没有依据时保留待核实。',
            ],
            [
              '最后有没有交付',
              '分开呈现阶段验收、合入、发布与复盘。已结束可按收尾结果筛选。',
              '只报告可核实的结论。缺少证据不可推成已发布或已验证。',
            ],
          ]}
        />
      </Block>
      <Block title="工作台与会话" action={<Open to="lookup/capacity">并发名额</Open>}>
        <GridTable
          cols={['场景', '展示内容', '判定条件']}
          rows={[
            [
              <Open to="scene/single">单项在办</Open>,
              '任务、阶段和下一步',
              '台账与会话同单元、同轮次且均运行才标为执行中。',
            ],
            [
              <Open to="scene/idle">没有在办</Open>,
              '收尾结果或历史采集入口',
              '仅在已查全且无在办时显示完成标识。',
            ],
            [
              <Open to="scene/partial">覆盖不全</Open>,
              '已查范围、异常工程与原因',
              '离线、缺账号、查询不全分开标记。',
            ],
            [
              <Open to="runtime/queue/groups">跨工程并发</Open>,
              '#341 在全机计一次，在 loop 与 xxnbot 组各计一次。',
              '按需求、单元、轮次去重。跟进另计，台账不能证明有空位。',
            ],
            [
              <Open to="issues/activity/24">会话与模型</Open>,
              '#24 的阶段交付有两个候选，群跟进使用工具默认。',
              '按会话角色查当前配置。没有实际调用记录时保留未采集。',
            ],
            ['进度简报', '阶段、等待、阻塞、会话与配置变化', '仅比较两次都查全且登记平台相同的主仓。'],
            ['本次未见', '缺失数量，待核实', '只有明确收尾记录才算已结束。'],
          ]}
        />
      </Block>
      <Block title="快照">
        <GridTable
          cols={['场景', '必须显示', '可继续做什么']}
          rows={[
            ['刚采集', '本地采集时间、工程覆盖范围、负责人范围', '观察已知进度，检查来源'],
            ['超过 24 小时', '旧快照标识与原采集时间', '打开数据来源，重新采集'],
            ['缺少历史或成本', '未采集、未提供，禁止按 0 展示', '补采历史或查询原单'],
            ['采集失败', '终端报告错误，不覆盖可用旧文件', '修正配置或连接，再刷新'],
          ]}
        />
      </Block>
    </>
  )
}
function ModelGuide() {
  const [choice, choose] = useState('change')
  const me = personalContext(sample)
  const edits = {}
  const models = me.config.models
  if (choice !== 'current')
    edits[draftKey(me, '个人', 'models.stage')] = {
      value: [{ model: 'studio/pine @medium', use: '通用阶段' }],
    }
  if (choice === 'follow') edits[draftKey(me, '个人', 'models.delivery')] = { remove: true }
  const inherited = stageOverrides(models, edits)
  return (
    <div class="box sandbox">
      <div class="between wrap">
        <b>沿用通用候选　{inherited.length} 个阶段</b>
        <Segments
          label="角色候选示例"
          values={[
            ['current', '当前配置'],
            ['change', '换通用模型'],
            ['follow', '交付也沿用'],
          ]}
          value={choice}
          onChange={choose}
        />
      </div>
      <div class="role-sample" aria-live="polite">
        {['stage', ...baseStages].map((key) => {
          const entry = modelAfter(me, key, edits)
          const changed = namesFor(entry) !== namesFor(models[key]) || entry.source !== models[key]?.source
          return (
            <div key={key} class={'spec-role' + (changed ? ' changed' : '')}>
              <span>{slots[key]}</span>
              <code>{namesFor(entry) || '未设置'}</code>
              <small>{roleSource(entry)}</small>
              {changed ? <Pill tone="blue">会改变</Pill> : <small>保持</small>}
            </div>
          )
        })}
      </div>
    </div>
  )
}
function Config({ win }) {
  const [personal, setPersonal] = useState('20'),
    [local, setLocal] = useState('15')
  const effective = local || personal || '15',
    source = local ? '工程覆盖' : personal ? '个人偏好' : '内置默认'
  const path = win
    ? ['%USERPROFILE%\\.xxn-loop\\preferences.yaml', '项目\\.xxn-loop\\preferences.yaml']
    : ['~/.xxn-loop/preferences.yaml', '项目/.xxn-loop/preferences.yaml']
  const options = [
    ['', '沿用上层'],
    ['10', '10 分钟'],
    ['15', '15 分钟'],
    ['20', '20 分钟'],
    ['30', '30 分钟'],
  ]
  return (
    <>
      <div class="sandbox box">
        <div class="between wrap">
          <b class="line">
            <I n="clock" size={18} />
            巡检间隔
          </b>
          <code>patrol.interval_minutes</code>
        </div>
        <div class="cascade">
          <div>
            <small>内置默认</small>
            <b>15 分钟</b>
          </div>
          <I n="right" />
          <div>
            <small>个人偏好</small>
            <ButtonSelect label="示例个人偏好" options={options} value={personal} onChange={setPersonal} />
          </div>
          <I n="right" />
          <div>
            <small>工程偏好</small>
            <ButtonSelect label="示例工程偏好" options={options} value={local} onChange={setLocal} />
          </div>
          <I n="right" />
          <div aria-live="polite">
            <small>该工程生效值</small>
            <b>{effective} 分钟</b>
            <span>{local === personal && local ? '工程固定同值' : source}</span>
          </div>
        </div>
      </div>
      <Block title="配置来源" action={<Open to="settings">配置总览</Open>}>
        <GridTable
          cols={['来源', '典型位置', '范围与限制']}
          rows={[
            ['内置默认', '随 Loop 版本提供', '没有适用的显式设置时生效。'],
            ['个人偏好', <code>{path[0]}</code>, '影响没有对应工程覆盖的仓。角色模型与并发上限只在这里设。'],
            ['工程覆盖', <code>{path[1]}</code>, '作用于该工程允许覆盖的字段。移除显式值后重新继承。'],
            [
              '仓库登记',
              <code>.loop-config.json</code>,
              '登记主检出、平台、账号、工程组、轨道与合并策略，独立于偏好层级。',
            ],
            [
              '本次路线',
              '需求中的路线记录',
              '新建时由档位预设、个人显式值、工程显式值、本次显式值依次覆盖。',
            ],
          ]}
        />
      </Block>
      <Block title="配置入口">
        <GridTable
          cols={['要办的事', '默认看什么', '继续操作']}
          rows={[
            [
              <Open to="settings/roles">换模型</Open>,
              '角色职责、当前候选的完整标识与用途。按模型反查使用它的角色。',
              '选择已有候选或填写标识，维护用途、先后和移除后的回退。只有共享同一来源的角色会跟随。',
            ],
            [
              <Open to="settings/rules">查确认点</Open>,
              '六段流程上标出用户确认、阶段入口暂停、自动衔接。',
              '只看停点，选节点看理由。档位试算与当前偏好分别标注。合主分支确认始终锁定。',
            ],
            [
              <Open to="settings/limits">查占用与提醒</Open>,
              '全机主线、工程组与跟进名额。巡检间隔、提醒和宽限分开。',
              '按问题选择一个字段，解释单位、边界、来源和变化后果。能跳到实际会话检查。',
            ],
            [
              <Open to="settings/follow">调整群跟进</Open>,
              '工作时段、工作日与轮询偏好。',
              '已启动跟进还需看本次记录与路线，偏好不能当作实时调度证据。',
            ],
            [
              <Open to="settings/tracks">核对分支</Open>,
              '登记位置、主检出、工程组、平台、轨道与合并约束。',
              '从工程清单进入具体仓库，定位登记层。审批、检查与本次授权分开。',
            ],
            [
              <Open to="settings/files">看偏好原文</Open>,
              '个人已设值与原文。选择工程后展示本仓显式值、层级对照和原文。',
              '区分值不同和仅来源不同。固定同值时，个人设置以后再改，这个工程也不会跟随。',
            ],
            [
              <Open to="settings/hints">读提示词</Open>,
              '团队、本机分仓、个人依次补充，各自有出处。',
              '可以分别阅读、查词或合并阅读。不能把文字的追加关系画成字段覆盖。',
            ],
          ]}
        />
      </Block>
      <Block title="模型继承" action={<Open to="settings/roles">角色模型</Open>}>
        <ModelGuide />
      </Block>
      <Block title="变更预览">
        <div class="step-rail">
          {[
            ['查看范围', '全部工程、工程组或单个工程'],
            ['修改位置', '本机个人偏好、具体工程或登记文件'],
            ['影响范围', '按工程对照原值、预览值与来源'],
            ['撤回', '移除单项草稿或清除本层设置以恢复继承'],
          ].map(([label, why], j) => (
            <div key={label}>
              <span>{j + 1}</span>
              <b>{label}</b>
              <p>{why}</p>
            </div>
          ))}
        </div>
        <p class="ref-note">工程文件共享后，使用该文件的成员才会受到影响。</p>
      </Block>
      <Block title="原文与校验" action={<Open to="settings/files">偏好与原文</Open>}>
        <GridTable
          cols={['看到的状态', '可以判断什么', '不能据此判断什么']}
          rows={[
            ['已加载', '配置校验确认使用了这份文件。', '每个值都来自它。仍需看逐项来源和优先级。'],
            ['有内容 / 空文件', '读取到可展示的原文或只有空白。', '正文一定已生效。校验与原文采集是两件事。'],
            [
              '未配置 / 未启用',
              '约定位置没有文件，或文件存在但本次未采用。',
              '所有工程都没有个人或团队习惯。',
            ],
            [
              '未采集 / 已跳过 / 读取失败',
              '没有可供展示的可靠正文，提示可查的路径和补查方式。',
              '不存在内容。不能拿样例补齐缺失的真实值。',
            ],
            ['未核实 / 需核查', '缺少证据或校验失败，保留已有可读依据。', '不可靠的字段可直接用于修改。'],
          ]}
        />
      </Block>
      <Block title="操作边界">
        <Note tone="amber" icon="lock">
          合并主分支始终需要用户确认。开启仓库代合策略只表示仓库允许，还需本次授权、候选与目标一致，以及通过门禁。
        </Note>
        <p class="ref-note">
          只有阶段 1 至 5
          可沿用通用阶段，其余角色独立。未采集模型名称时只显示已知信息。预览中的片段按文件分组，须保留其他配置。
        </p>
      </Block>
    </>
  )
}

function ReviewGuide() {
  const [mode, change] = useState('known'),
    [late, setLate] = useState(true)
  const repo = { id: 'sample/loop', mark: mode === 'first' ? null : { high: 80, pending: [76] } }
  const status = {
    filter: { include_ended: mode !== 'missing' },
    incomplete_repos: [],
    offline_skipped_repos: [],
    issues: [76, 79, 80, 85, 88].map((number) => ({
      repo: repo.id,
      number,
      lifecycle: number === 88 || (number === 76 && !late) ? '在跑' : '已结束',
    })),
  }
  const row = waterRows({ repos: [repo], status, library: { marksKnown: true } })[0]
  return (
    <>
      <div class="box sandbox water-demo">
        <div class="between wrap">
          <b class="line">
            <I n="chart" size={17} />
            {mode === 'first' ? '本机尚无水位' : '上次水位 #80　·　保留 #76'}
          </b>
          <Segments
            label="盘点示例场景"
            value={mode}
            onChange={change}
            values={[
              ['known', '有水位'],
              ['first', '首次盘点'],
              ['missing', '缺少历史'],
            ]}
          />
        </div>
        <div class="spec-water-line" aria-live="polite">
          {status.issues.map((i) => {
            const n = i.number
            const used = row.selected.includes(i)
            const status =
              mode === 'missing'
                ? '历史未读'
                : used
                ? row.late.includes(i)
                  ? '低号补结'
                  : mode === 'first'
                  ? '首次候选'
                  : '新增结单'
                : i.lifecycle === '已结束'
                ? '已覆盖'
                : '仍在进行'
            return (
              <div
                key={n}
                class={
                  'spec-water-point' +
                  (used ? ' included' : '') +
                  (n === 80 && mode !== 'first' ? ' high' : '')
                }
              >
                <b>#{n}</b>
                <i />
                <span>{status}</span>
              </div>
            )
          })}
        </div>
        <div class="between wrap">
          <label class="water-switch">
            <input
              type="checkbox"
              checked={late}
              disabled={mode === 'missing'}
              onChange={(e) => setLate(e.currentTarget.checked)}
            />
            #76 已结单
          </label>
          <div class="water-answer" role="status">
            本轮待盘点　<b>{row.quantity == null ? '待核实' : row.quantity + ' 条'}</b>
          </div>
        </div>
      </div>
      <Block title="复盘依据" action={<Open to="retro/queue">查看待盘点</Open>}>
        <GridTable
          cols={['判断', '可靠依据', '不能推断的事']}
          rows={[
            ['是否结单', '本单生命周期与收尾结果。可以是完成、暂停收尾或放弃。', '已结束不保证已上线。'],
            [
              '是否做过本单复盘',
              '路线是否安排、复盘阶段是否在进行、可核实的结果。',
              '打开收尾复盘开关，不等于产生了结论。',
            ],
            [
              '是否纳入跨单盘点',
              '读取本机每仓的水位与保留低号，逐条匹配可确认的结单。',
              '离线、缺历史、水位读取失败都不能算作无新增。',
            ],
            [
              '改进是否有效',
              '建议的采纳记录、目标需求、验证基线和结果。',
              '有建议不等于已转单，有单号也不等于已解决。',
            ],
          ]}
        />
      </Block>
      <Block title="复盘记录">
        <div class="ref-links">
          {[
            [
              'friction',
              'chat',
              '摩擦记录',
              '保留未绑定工程的观察。查看文字、阶段、分类与原始记录。可明确选全局、工程或需求起草。',
            ],
            [
              'reports',
              'book',
              '复盘报告',
              '先读问题与结论，再查来源需求和完整报告。分清建议、指标、基线和停止条件。',
            ],
            [
              'actions',
              'review',
              '改进跟踪',
              '区分待核实、已采纳、已转单和已验证。允许带着建议和证据起草需求，标明仍是本地草稿。',
            ],
            [
              'results',
              'stack',
              '交付记录',
              '按工程、结果或编号核对单项结论、耗时和成本。打开原需求可查看设计及验收依据。',
            ],
          ].map(([route, icon, title, text]) => (
            <a key={route} href={dst('retro/' + route)} target="_blank" rel="noopener">
              <I n={icon} size={19} />
              <div>
                <b>{title}</b>
                <p>{text}</p>
              </div>
              <I n="arrow" size={15} />
            </a>
          ))}
        </div>
      </Block>
      <Block title="覆盖范围" action={<Open to="retro/method">增量与脱敏</Open>}>
        <GridTable
          cols={['内容', '范围']}
          rows={[
            ['水位', 'Loop 按工程保存在本机。仅反映本机盘点记录。'],
            ['全局摩擦', '包含未绑定工程的记录。'],
            ['跨工程报告', '至少一个来源命中当前范围时保留整份报告，同时标明命中数。'],
          ]}
        />
      </Block>
    </>
  )
}
const railWidth = (w) => tokens.layout.navigation.find(([lo, hi]) => w >= lo && (hi == null || w <= hi))[2]
function Layout({ win, density }) {
  const [w, setW] = useState(1440),
    [panel, toggle] = useState(false)
  const rail = railWidth(w),
    mini = w <= 720,
    wide = w >= 1550,
    row = density === 'compact' ? 48 : wide ? 66 : 55
  const gutter = mini ? 16 : w <= 1130 ? 24 : w <= 1290 ? 30 : Math.min(56, w * 0.031)
  const canvas = Math.min(w - rail, 1360),
    content = canvas - gutter * 2,
    start = rail + (w - rail - canvas) * 0.5 + gutter
  const drawer = Math.min(w, Math.max(440, Math.min(w * 0.37, 580))),
    left = mini
      ? content
      : (content - (w <= 860 ? 12 : w <= 1290 ? 16 : 20)) * (w <= 860 ? 0.46 : w <= 1130 ? 0.46 : 0.42)
  const height = mini ? 790 : 660,
    top = mini ? 68 : w <= 1130 ? 79 : wide ? 100 : 90,
    btm = top + (mini ? 362 : 197)
  const Bar = ({ x, y, len, max = 12, color = 'current', r = 5 }) => (
    <rect x={x} y={y} width={len} height={max} rx={r} fill={'var(--' + color + ')'} />
  )
  return (
    <>
      <div class="sandbox box">
        <div class="between wrap">
          <div class="line">
            <I n="monitor" />
            <b>{w} px</b>
          </div>
          <div class="ref-chipline">
            {[640, 960, 1120, 1280, 1440, 1728].map((v) => (
              <button aria-pressed={v === w} onClick={() => setW(v)}>
                {v}
              </button>
            ))}
          </div>
          <Button
            cl={panel ? 'plain' : 'outline'}
            icon="panel"
            aria-pressed={panel}
            onClick={() => toggle(!panel)}
          >
            {panel ? '关闭抽屉' : '展开详情'}
          </Button>
        </div>
        <div class="device-surround">
          <svg
            role="img"
            aria-label={'工作台 ' + w + ' 像素，导航 ' + rail + ' 像素，' + (panel ? '显示详情抽屉' : '总览')}
            viewBox={'0 0 ' + w + ' ' + height}
            style={{ maxWidth: Math.round(w * 0.6) + 'px' }}
            xmlns="http://www.w3.org/2000/svg"
          >
            <rect width={w} height={height} fill="var(--card)" />
            {!!rail && (
              <>
                <Bar x={0} y={0} len={rail} max={height} color="side" r={0} />
                <Bar x={16} y={21} len={29} max={29} color="blue" r={9} />
                {rail > 65 && <Bar x={58} y={29} len={85} color="ink" />}
                {Array.from({ length: 9 }, (_, k) => (
                  <g>
                    <Bar
                      x={9}
                      y={78 + 47 * k}
                      len={rail - 18}
                      max={38}
                      color={k === 1 ? 'current' : 'side'}
                      r={7}
                    />
                    <Bar x={22} y={89 + 47 * k} len={16} max={16} color={k === 1 ? 'ink' : 'border'} />
                    {rail > 65 && (
                      <Bar
                        x={54}
                        y={92 + 47 * k}
                        len={68 + (k % 3) * 9}
                        max={10}
                        color={k === 1 ? 'ink' : 'border'}
                      />
                    )}
                  </g>
                ))}
              </>
            )}
            <Bar x={start} y={(top - 23) / 2} len={88} max={23} color="ink" />
            <Bar x={start + content - 89} y={(top - 32) / 2} len={89} max={32} color="solid" r={8} />
            <rect
              x={start}
              y={top}
              width={left}
              height={172}
              rx="14"
              stroke="var(--border)"
              fill="var(--card)"
              stroke-width="2"
            />
            <circle
              cx={start + left * 0.29}
              cy={top + 86}
              r={48}
              stroke="var(--violetbg)"
              stroke-width="16"
              fill="none"
            />
            <circle
              cx={start + left * 0.29}
              cy={top + 86}
              r={48}
              stroke="var(--blue)"
              stroke-dasharray="190 200"
              stroke-width="16"
              fill="none"
            />
            {[0, 1, 2, 3].map((j) => (
              <Bar x={start + left * 0.55} y={top + 34 + 30 * j} len={left * 0.34} max={12} />
            ))}
            {Array.from({ length: 3 }, (_, k) => {
              const x = mini ? start : start + left + 19,
                y = (mini ? top + 186 : top) + k * 58,
                width = mini ? content : content - left - 19
              return (
                <g>
                  <Bar x={x} y={y} len={width} max={52} r={8} color="pane" />
                  <Bar x={x + 14} y={y + 10} len={31} max={31} color={['violetbg', 'bluebg', 'redbg'][k]} />
                  <Bar x={x + 56} y={y + 13} len={width * 0.47} max={10} color="border" />
                  <Bar x={x + 56} y={y + 31} len={width * 0.33} max={8} />
                </g>
              )
            })}
            <Bar x={start} y={btm} len={content} max={44} color="side" r={10} />
            {Array.from({ length: 5 }, (_, k) => (
              <g>
                <Bar x={start} y={btm + 72 + row * k} len={content * 0.32} color="border" />
                <Bar x={start + content * 0.43} y={btm + 72 + row * k} len={content * 0.15} />
                {w > 860 && (
                  <Bar
                    x={start + content * 0.69}
                    y={btm + 72 + row * k}
                    len={content * 0.12}
                    max={8}
                    color="blue"
                  />
                )}
                <Bar
                  x={start + content * 0.87}
                  y={btm + 66 + row * k}
                  len={content * 0.11}
                  max={23}
                  color={['bluebg', 'amberbg', 'bluebg', 'redbg', 'violetbg'][k]}
                />
              </g>
            ))}
            {panel && (
              <>
                <rect width={w} height={height} fill="var(--overlay)" />
                <Bar x={w - drawer} y={0} len={drawer} max={height} color="card" r={0} />
                <Bar x={w - drawer + 26} y={36} len={drawer * 0.55} max={20} color="ink" />
                <Bar x={w - drawer + 26} y={100} len={drawer - 52} max={89} color="bluebg" r={12} />
                {[0, 1, 2, 3, 4].map((k) => (
                  <g>
                    <circle
                      cx={w - drawer + 45}
                      cy={245 + k * 68}
                      r={13}
                      fill={k < 3 ? 'var(--blue)' : 'var(--current)'}
                    />
                    <Bar x={w - drawer + 81} y={238 + k * 68} len={drawer * 0.35} max={14} color="border" />
                  </g>
                ))}
              </>
            )}
          </svg>
        </div>
        <input
          class="range"
          type="range"
          aria-label="预览窗口宽度"
          min="390"
          max="1920"
          step="1"
          value={w}
          onInput={(e) => setW(Number(e.currentTarget.value))}
        />
        <div class="ref-measures" aria-live="polite">
          {[
            ['导航', rail ? rail + ' px' : '浮层'],
            ['内容宽度', Math.round(content) + ' px'],
            ['列表行高', mini ? '≥ 60 px' : row + ' px'],
            ['详情宽度', Math.round(drawer) + ' px'],
          ].map(([s, v]) => (
            <div>
              <small>{s}</small>
              <b>{v}</b>
            </div>
          ))}
        </div>
      </div>
      <Block
        title="窗口断点"
        sub="内容容器最大宽 1360 px，左右内边距包含在内。低于或等于 720 px 高的桌面窗口会压缩顶栏。"
      >
        <GridTable
          cols={['窗口宽度', '导航', '内容处理']}
          rows={[
            ['≥ 1550 px', '242 px', '留足左右空白，舒适列表增至 66 px。'],
            ['1291 – 1549 px', '220 px', '总览两列约 42% 与 58%，栏间距 20 px。'],
            ['1131 – 1290 px', '202 px', '缩小卡片内距与列距，左右留白 30 px。'],
            ['1021 – 1130 px', '187 px', '左右留白 24 px，缩短阶段列。'],
            ['721 – 1020 px', '62 px 图标栏', '860 px 及以下隐藏完成段条，保留标题、阶段和状态。'],
            ['≤ 720 px', '248 px 浮层', '首页改为单列，工程和阶段移到标题下，主操作保留图标。'],
          ]}
        />
        <p class="ref-note">
          桌面手动收起为 64 px。详情宽度随窗口取 37%，限定在 440 至 580 px
          内，且不超过视窗。阅读需求设计时可加宽至 {tokens.layout.readingDrawer.max}{' '}
          px。内容滚动时保留身份与标签栏。
        </p>
      </Block>
      <Block title="专注阅读" action={<Open to="issues/design/482">试读一份设计</Open>}>
        <GridTable
          cols={['阅读情境', '版面', '保留的上下文']}
          rows={[
            [
              '核对一条信息',
              '在需求详情、偏好或报告中直接读。长文提供按标题生成的目录。',
              '始终可以找回出处及文本版本。',
            ],
            [
              '专注读长文',
              '最大宽度 ' +
                tokens.layout.focusReading.max +
                ' px，正文宽度 42 em。小、中、大字号分别为 14、16、19 px。',
              '记住当前段落或查找命中。退出后回原处继续处理。',
            ],
            [
              '窗口压窄',
              '740 px 及以下专注阅读铺满窗口，工具栏允许换行。',
              '优先保证正文和查找可用。必要时收起侧边目录。',
            ],
            [
              '逐字复核',
              '切到原文保留文件的段落、缩进、标记和注释。',
              '疑似敏感片段已隐藏时给出提示，原文中未取到的内容保持缺失。',
            ],
          ]}
        />
      </Block>
      <Block title="平台差异">
        <div class="ref-band">
          {[false, true].map((flag) => (
            <div>
              <div class="between">
                <b>{flag ? 'Windows' : 'macOS'}</b>
                {win === flag && (
                  <Pill tone="blue" icon="monitor">
                    当前预览
                  </Pill>
                )}
              </div>
              <Row name="搜索">
                <kbd>{flag ? 'Ctrl + K' : '⌘ K'}</kbd>
              </Row>
              <Row name="正文与中文">{flag ? 'Segoe UI / 微软雅黑 UI' : '系统字体 / 苹方'}</Row>
              <Row name="按钮圆角">{flag ? '6 px' : '8 px'}</Row>
              <Row name="原文与历史">
                <code>{flag ? 'ReadLocal.cmd' : 'ReadLocal.command'}</code>
              </Row>
              <Row name="轻量版 · 在办">
                <code>{flag ? 'Refresh.cmd' : 'Refresh.command'}</code>
              </Row>
              <Row name="轻量版 · 含历史">
                <code>{flag ? 'RefreshHistory.cmd' : 'RefreshHistory.command'}</code>
              </Row>
            </div>
          ))}
        </div>
        <p class="ref-note">
          平台预览调整字体顺序、示例路径与快捷键提示，真实路径保持原样。原生标题栏、缩放比例和辅助技术需分别在目标系统验收。
        </p>
      </Block>
    </>
  )
}
function luminance(hex) {
  const full = hex.length === 4 ? '#' + [...hex.slice(1)].map((d) => d + d).join('') : hex
  return [0, 1, 2].reduce((n, j) => {
    let c = parseInt(full.slice(1 + 2 * j, 3 + 2 * j), 16) / 255
    return n + (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4) * [0.2126, 0.7152, 0.0722][j]
  }, 0)
}
function Visual({ dark, win }) {
  const [colors, paint] = useState({})
  const pairs = tokens.contrastPairs
  const neutrals = [
    ['画布', 'bg'],
    ['表面', 'card'],
    ['导航', 'side'],
    ['弱底', 'fog'],
    ['选中', 'current'],
    ['分隔', 'rule'],
    ['标题', 'ink'],
    ['强调', 'blue'],
  ]
  useEffect(() => {
    const css = getComputedStyle(document.documentElement),
      keys = [...pairs, ...neutrals].flatMap((p) => p.slice(1))
    paint(Object.fromEntries(keys.map((k) => [k, css.getPropertyValue('--' + k).trim()])))
  }, [dark])
  return (
    <>
      <div class="colorline">
        {neutrals.map(([label, key]) => (
          <div>
            <i style={{ background: 'var(--' + key + ')' }} />
            <strong>{label}</strong>
            <code>{colors[key]}</code>
          </div>
        ))}
      </div>
      <Block
        title="文字与背景对比"
        action={
          <a
            class="btn outline ref-open"
            download="Lite-Loop.tokens.json"
            href={
              'data:application/json;charset=utf-8,' + encodeURIComponent(JSON.stringify(tokens, null, 2))
            }
          >
            <I n="tray" size={16} />
            导出设计变量
          </a>
        }
        sub="常规文字对比度 ≥ 4.5∶1"
      >
        <div class="ref-pairs">
          {pairs.map(([s, f, b]) => {
            const x = luminance(colors[f] || '#fff'),
              y = luminance(colors[b] || '#fff'),
              score = (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05)
            return (
              <div class="pair">
                <span style={{ background: 'var(--' + b + ')', color: 'var(--' + f + ')' }}>{s}</span>
                <div>
                  <code>
                    --{f} / --{b}
                  </code>
                  <small>
                    {colors[f]}　{colors[b]}
                  </small>
                </div>
                <b class={score >= 4.5 ? '' : 'tinted red'}>{score.toFixed(2)}∶1</b>
              </div>
            )
          })}
        </div>
      </Block>
      <Block
        title="字号与字重"
        sub={
          (win ? 'Segoe UI、微软雅黑 UI' : '系统字体、苹方') +
          ' 优先，数字使用等宽字形。路径、命令、版本和提交标识使用等宽字体。'
        }
      >
        <div class="type-scale">
          {tokens.typography.map(({ size: px, weight: wt, name: d }, index) => {
            const t = [
              '工作台',
              '需求分布',
              '跨仓需求的合并前校验',
              '等待你确认需求设计与测试期望。',
              '工程偏好覆盖了个人偏好。',
              'xxn-lite-loop   #336   ·   阶段 3.1',
            ][index]
            return (
              <div>
                <code>
                  {px} / {wt}
                </code>
                <span style={{ fontSize: px + 'px', fontWeight: wt }}>{t}</span>
                <small>{d}</small>
              </div>
            )
          })}
        </div>
      </Block>
      <Block title="间距、形状与图标">
        <div class="ref-band">
          <div>
            <b>间距阶梯</b>
            <div class="spaces">
              {tokens.spacing.map((n) => (
                <span>
                  <i style={{ width: n + 'px' }} />
                  {n}
                </span>
              ))}
            </div>
            <p>同组控件相距 4 至 8 px，内容块 12 至 16 px，独立区域 20 至 32 px。</p>
          </div>
          <div>
            <b>圆角与层次</b>
            <div class="radii">
              {Object.values(tokens.radius).map((n) => (
                <span style={{ borderRadius: n + 'px' }}>{n}</span>
              ))}
            </div>
            <p>状态与控件圆角较小，内容使用细边框。总览面板 15 px，弹窗 16 px。</p>
          </div>
        </div>
        <div class="ref-icons">
          {links.map(([k, t, icon]) => (
            <span>
              <I n={icon} size={20} />
              <small>{t}</small>
            </span>
          ))}
        </div>
        <p class="ref-note">
          导航图标以 24 单位画布描边，常规显示 18 px，行内 14 至 17
          px。选中同时改变底色和字重。悬浮提示补充名称。
        </p>
      </Block>
    </>
  )
}

function Control({ win, density }) {
  const [v, input] = useState('20'),
    [open, set] = useState(false),
    n = Number(v)
  const err = !Number.isInteger(n) || n < 5 || n > 120
  return (
    <>
      <div class="sandbox box">
        <div class="between wrap">
          <div class="wrap g12">
            <h3>巡检间隔</h3>
            <span class="sub f13">5–120 分钟</span>
          </div>
          <Pill tone="violet" icon="folder">
            xxn-lite-loop · 工程偏好
          </Pill>
        </div>
        <div class="ref-form">
          <label class="line">
            <input
              type="number"
              min="5"
              max="120"
              step="1"
              aria-label="示例巡检间隔"
              aria-describedby="validation"
              aria-invalid={err}
              value={v}
              onInput={(e) => input(e.currentTarget.value)}
            />
            分钟
          </label>
          <span id="validation" aria-live="polite" class={'f13 ' + (err ? 'red tinted' : 'sub')}>
            {err ? (
              '请输入 5 至 120 的整数。'
            ) : n === 15 ? (
              '与当前设置相同'
            ) : (
              <span class="line">
                <span>当前 15 分钟</span>
                <I n="arrow" size={15} />
                <b>{n} 分钟</b>
              </span>
            )}
          </span>
          <div class="line">
            <Button cl="outline" onClick={() => input('15')}>
              重置
            </Button>
            <Button cl="primary" disabled={err || n === 15} onClick={() => set(true)}>
              预览变更
            </Button>
          </div>
        </div>
      </div>
      {open && (
        <Dialog label="示例预览" close={() => set(false)}>
          <DialogTitle label="预览变更" close={() => set(false)} />
          <div class="dialog-body stack">
            <div class="line">
              <ProjectMark id="loop" />
              <b>xxn-lite-loop</b>
            </div>
            <Row name="巡检间隔" sub="工程偏好">
              15 分钟 <I n="right" /> <b>{n} 分钟</b>
            </Row>
            <Code caption="工程偏好片段" text={'patrol:\n  interval_minutes: ' + n} />
          </div>
          <footer class="dialog-foot">
            <Button cl="primary" onClick={() => set(false)}>
              返回修改
            </Button>
          </footer>
        </Dialog>
      )}
      <Block title="控件和反馈">
        <GridTable
          cols={['控件', '交互要求', '错误或退出']}
          rows={[
            [
              '控件高度',
              density === 'compact' ? '紧凑 · 数值框与按钮 31 px' : '舒适 · 数值框与按钮 34 px',
              '触控目标至少 44 px。',
            ],
            [
              '按钮',
              '每一操作区只突出一个主动作。可复制的预览、真实写入和仅查看用法分开命名。',
              '不可执行时紧邻说明原因。',
            ],
            [
              '页签与分段',
              '切换页签只改变内容区。分段选择用按下状态标识当前项，支持方向键。',
              '切回保留已有窗口草稿。',
            ],
            [
              '列表与抽屉',
              '整行可打开，长标题悬浮看全，详情中自然换行。保留阶段和所属工程。',
              '关闭返回列表原位置。',
            ],
            [
              '新建与调整',
              '标记本地草稿。校验单位、时段、整数范围、上下限与覆盖关系。',
              '有未保存编辑时再次确认放弃。',
            ],
            [
              '复制与提示',
              '成功用文字和图标反馈。行内错误留在原位置。',
              '系统拒绝剪贴板时选中文字，可手动复制。',
            ],
            ['空白与缺失', '区分没有匹配、尚未采集、未覆盖和确实为空。', '分别提供清筛选、重采或核查入口。'],
          ]}
        />
      </Block>
      <Block title="键盘路径">
        <div class="ref-band">
          <div>
            {[
              [win ? 'Ctrl + K' : '⌘ K', '全局搜索'],
              ['/', '打开搜索'],
              ['N', '新建需求草稿'],
              ['?', '外观与快捷键'],
            ].map(([k, t]) => (
              <Row name={t}>
                <kbd>{k}</kbd>
              </Row>
            ))}
          </div>
          <div>
            {[
              ['↑ ↓  Enter', '选择并打开检索项'],
              ['↑ ↓  Home  End', '浏览需求与历史列表'],
              ['← →  Home  End', '切换分段'],
              [
                win ? 'Ctrl + F' : '⌘ F',
                '正文阅读区有焦点时，进入文内查找。Enter 下一处，Shift + Enter 上一处。',
              ],
              ['Esc · 专注阅读', '查找框内先清词。退出专注阅读后恢复正文与焦点，下一次才关闭详情。'],
              ['Tab  /  Shift + Tab', '前后移动焦点'],
              ['Esc', '关闭最上层或返回来处'],
            ].map(([k, t]) => (
              <Row name={t}>
                <kbd>{k}</kbd>
              </Row>
            ))}
          </div>
        </div>
        <p class="ref-note">
          工程表按上下键可切换工程名称，Tab
          进入可用的数量和配置入口。分类横向放不下时，右端菜单可直接选全部分类。组合输入期间不拦截快捷键。文本或选择控件内停用单键入口。焦点轮廓
          2 px，搜索配置后聚焦目标行。
        </p>
      </Block>
      <Block title="动效和可访问性">
        <div class="ref-three">
          <Tile icon="progress" title="140 至 200 ms">
            颜色变化约 140 ms，打开弹窗 180 ms，抽屉进入 200 ms。系统减少动态效果时取消过渡。
          </Tile>
          <Tile icon="panel" title="键盘可达">
            环图旁保留可聚焦的文字分类。弹窗内管理焦点，退出时尽量返回触发控件。
          </Tile>
          <Tile icon="monitor" title="高对比与触控">
            强制颜色模式保留选中轮廓与标签边框。粗指针控件目标高度 44 px，实机复核触控与缩放。
          </Tile>
        </div>
      </Block>
    </>
  )
}
function Index() {
  const find = useRef(null)
  const [mode, set] = useState('config'),
    [query, search] = useState(''),
    [category, pick] = useState('')
  const isC = mode === 'config',
    defaults = isC ? configItems : commands,
    header = isC ? ['配置字段', '入口', '编辑层', '取值约束'] : ['名称与用法', '类别', '类型', '说明']
  const replacement = !isC && replacementFor(query)
  const legacy = !isC && !category && !query.trim()
  const list = defaults.filter((v) => {
    if (category && (isC ? v.tab : v.category) !== category) return false
    if (replacement) return isReplacement(v, replacement)
    return includes(
      isC
        ? [v.label, v.key, v.help, v.tab, v.group].join(' ')
        : [v.name, v.cmd, v.category, v.desc, v.kind].join(' '),
      query
    )
  })
  return (
    <>
      <div class="ref-search">
        <Segments
          value={mode}
          label="索引范围"
          values={[
            ['config', '配置项 ' + configItems.length],
            ['tools', '工具入口 ' + commands.length],
          ]}
          onChange={(k) => {
            set(k)
            pick('')
            search('')
          }}
        />
        <label class="inputWithI">
          <I n="search" />
          <input
            type="search"
            value={query}
            ref={find}
            aria-label="查找字段或命令"
            placeholder="查找名称、说明或标识"
            onInput={(e) => search(e.currentTarget.value)}
          />
        </label>
        <ButtonSelect
          value={category}
          label="索引分类"
          options={[
            ['', '全部分类'],
            ...[...new Set(defaults.map((v) => (isC ? v.tab : v.category)))].map((t) => [t, t]),
          ]}
          onChange={pick}
        />
      </div>
      <div class="between wrap">
        <div class="line wrap">
          {(query || category) && (
            <span class="sub f13" role="status">
              {list.length} 项匹配
            </span>
          )}
        </div>
        <Open to={isC ? 'settings' : 'tools'}>{isC ? '进入配置中心' : '进入工具与帮助'}</Open>
      </div>
      {replacement && (
        <p class="retired-result">
          <b>{replacement.cmd} 已停用。</b>
          {replacement.why}
        </p>
      )}
      {legacy && (
        <details class="retired-tools">
          <summary>已停用命令 {retired.length}</summary>
          {retired.map((x) => (
            <p key={x.cmd}>
              <code>{x.cmd}</code>　→　<b>{x.name}</b>
              <br />
              {x.why}
            </p>
          ))}
        </details>
      )}
      {list.length ? (
        <GridTable
          cols={header}
          rows={list.map((v) =>
            isC
              ? [
                  <div>
                    <b>{v.label}</b>
                    <code>{v.key}</code>
                  </div>,
                  <Open to={'settings/' + tabKeys[v.tab] + '/' + encodeURIComponent(v.key)}>{v.tab}</Open>,
                  v.lock ? '只读' : v.only || '个人、工程',
                  constraint(v),
                ]
              : [
                  <div>
                    <Open to={v.route}>
                      <b>{v.name}</b>
                    </Open>
                    <code>{v.cmd}</code>
                  </div>,
                  v.category,
                  <Pill tone={v.kind.startsWith('会') ? 'amber' : 'muted'}>{v.kind}</Pill>,
                  v.desc,
                ]
          )}
        />
      ) : (
        <Empty title="没有匹配项" desc="可尝试字段名、命令或中文动作。">
          <Button
            onClick={() => {
              pick('')
              search('')
              find.current?.focus()
            }}
          >
            清除筛选
          </Button>
        </Empty>
      )}
    </>
  )
}

function Checks({ checks, setChecks, density, win, dark }) {
  const [group, groupBy] = useState(''),
    [state, byState] = useState(''),
    [q, change] = useState('')
  const [reset, confirm] = useState(false),
    [annotate, note] = useState('')
  const [single, focus] = useState(false),
    [pos, jump] = useState(0),
    [pinned, hold] = useState(null)
  const { ok, fail, open, total } = countResults(checks)
  const edit = (id, delta) => {
    confirm(false)
    if (delta.result !== undefined && state) hold(id)
    setChecks({ ...checks, [id]: { ...checks[id], ...delta } })
  }
  const filtered = tasks.filter(
    (t) =>
      (!group || t.group === group) &&
      (!state || pinned === t.id || (checks[t.id]?.result || 'open') === state) &&
      includes([t.id, t.group, t.title, t.action, t.outcome].join(' '), q)
  )
  const offset = Math.min(Math.max(0, pos), Math.max(0, filtered.length - 1))
  const all = single ? filtered.slice(offset, offset + 1) : filtered
  const next = filtered.map((t, i) => i).filter((i) => i !== offset && !checks[filtered[i].id]?.result)
  const pending = next.find((i) => i > offset) ?? next[0]
  const copy = reviewText(
    checks,
    win ? 'Windows' : 'macOS',
    density === 'compact' ? '紧凑' : '舒适',
    dark ? '深色' : '浅色'
  )
  const clear = () => {
    groupBy('')
    byState('')
    change('')
    hold(null)
    jump(0)
  }
  const fresh = (fn) => (v) => {
    fn(v)
    hold(null)
    jump(0)
  }
  const tab = [
    ['open', '未走查'],
    ['ok', '符合'],
    ['fail', '需调整'],
  ]
  return (
    <>
      <div class="walk-toolbar stack g12">
        <div class="check-header">
          <b>
            {ok + fail} / {total} 已走查
          </b>
          <progress aria-label="已走查" max={total} value={ok + fail} />
          <span class="line wrap f13" role="status">
            <span class="walk-pass">符合 {ok}</span>
            <span class="walk-fail">需调整 {fail}</span>
            <span class="sub">未走查 {open}</span>
          </span>
          <CopyText text={copy} label="复制走查记录" />
          <Button
            cl="ghost sm"
            icon="repeat"
            disabled={!Object.keys(checks).length}
            onClick={() => {
              if (!reset) return confirm(true)
              setChecks({})
              confirm(false)
              note('')
              clear()
            }}
          >
            {reset ? '确认清空' : '重置'}
          </Button>
          {reset && (
            <Button cl="outline sm" onClick={() => confirm(false)}>
              取消
            </Button>
          )}
        </div>
        <div class="wrap g8 ref-check-filter">
          <Segments
            label="走查方式"
            value={single}
            values={[
              [false, '清单'],
              [true, '逐项'],
            ]}
            onChange={(v) => {
              focus(v)
              byState('')
              hold(null)
              jump(0)
            }}
          />
          <label class="inputWithI">
            <I n="search" size={15} />
            <input
              type="search"
              aria-label="搜索验收场景"
              placeholder="查编号、操作或期望结果"
              value={q}
              onInput={(e) => fresh(change)(e.target.value)}
            />
          </label>
          <ButtonSelect
            label="验收主题"
            options={[['', '全部主题'], ...walks.map(([k]) => [k, k])]}
            value={group}
            onChange={fresh(groupBy)}
          />
          {!single && (
            <ButtonSelect
              label="走查结果"
              options={[['', '全部结果'], ...tab]}
              value={state}
              onChange={fresh(byState)}
            />
          )}
          {(group || q || state) && (
            <Button cl="ghost sm" onClick={clear}>
              清除条件
            </Button>
          )}
          <small>
            {single && all.length ? offset + 1 + ' / ' : ''}
            {filtered.length} 项
          </small>
        </div>
      </div>
      {all.length === 0 && (
        <Empty title="没有匹配的走查项" desc="可更换关键词或筛选条件。">
          <Button onClick={clear}>清除条件</Button>
        </Empty>
      )}
      {walks.map(([s]) => {
        const rows = all.filter((t) => t.group === s)
        if (!rows.length) return null
        return (
          <Block
            key={s}
            title={s}
            action={
              single ? (
                <div class="wrap g8">
                  <IconButton
                    icon="left"
                    label="上一项"
                    disabled={offset === 0}
                    onClick={() => jump(offset - 1)}
                  />
                  <IconButton
                    icon="right"
                    label="下一项"
                    disabled={offset >= filtered.length - 1}
                    onClick={() => jump(offset + 1)}
                  />
                  <Button cl="outline sm" disabled={pending == null} onClick={() => jump(pending)}>
                    下一项未走查
                  </Button>
                </div>
              ) : (
                <small>
                  {rows.filter((t) => checks[t.id]?.result).length} / {rows.length}
                </small>
              )
            }
          >
            <div class="walk-items">
              {rows.map(({ id, title, to, action, outcome }) => {
                const item = checks[id] || {},
                  expanded = single || item.result === 'fail' || annotate === id || !!item.text
                return (
                  <section key={id} class={'walk-item ' + (item.result || '')} aria-label={id + ' ' + title}>
                    <div class="walk-prose">
                      <h3>
                        <span>{id}</span>
                        {title}
                      </h3>
                      <p>{action}</p>
                      <p class="walk-expected">
                        <b>预期</b>
                        {outcome}
                      </p>
                    </div>
                    <div class="walk-result">
                      <Segments
                        label={id + ' 走查结果'}
                        values={tab}
                        value={item.result || 'open'}
                        onChange={(v) => edit(id, { result: v === 'open' ? '' : v })}
                      />
                      <div class="between wrap">
                        <button
                          class="link f13"
                          onClick={() => {
                            note(expanded ? '' : id)
                            if (!expanded || item.text || item.result === 'fail')
                              requestAnimationFrame(() => document.getElementById('test-' + id)?.focus())
                          }}
                        >
                          {expanded ? '记录观察' : '添加备注'}
                        </button>
                        <Open to={to}>打开示例</Open>
                      </div>
                    </div>
                    {expanded && (
                      <textarea
                        id={'test-' + id}
                        aria-label={id + ' 观察记录'}
                        placeholder="实际发生了什么？写下可以复现的操作和差异。"
                        rows="2"
                        value={item.text || ''}
                        onInput={(e) => edit(id, { text: e.target.value })}
                      />
                    )}
                  </section>
                )
              })}
            </div>
          </Block>
        )
      })}
      <p class="ref-note">关闭或刷新后清空本次走查。</p>
      <Block title="桌面端写入结果">
        <GridTable
          cols={['命令结果', '界面表述', '下一步']}
          rows={[
            ['rc=1', '前置条件未通过，尚未写入', '保留输入，定位待修正字段或环境。'],
            ['rc=2', '被守门条件拦截', '说明触发条件与正确角色，不提供越权入口。'],
            ['rc=3', '写入发生可重试故障', '显示影响范围，复核后再重试。'],
            ['rc=4', '部分内容已经落盘', '保留现场，展示恢复命令与结构化结果，禁止整批盲重试。'],
            ['rc=0 + WARNING', '业务已写入，派生同步有告警', '区分主记录与派生信息，提供复核入口。'],
            ['rc=0', '本次命令成功', '重新读取对应状态。其他验收或发布状态独立确认。'],
          ]}
        />
      </Block>
    </>
  )
}
const pageFromHash = () =>
  Math.max(
    0,
    nav.findIndex(([k]) => k === location.hash.slice(1))
  )
function Reference() {
  const [screen, set] = useState(pageFromHash),
    [os, choose] = useState(windows ? 'windows' : 'mac'),
    [theme, change] = useState('light'),
    [density, resize] = useState('normal'),
    [checks, setChecks] = useState({})
  const [key, title, icon, Content] = nav[screen],
    scroll = useRef(null)
  const jump = (i) => {
    if (i < 0 || i >= nav.length) return
    location.hash = nav[i][0]
    set(i)
  }
  useEffect(() => {
    const hash = () => set(pageFromHash())
    window.addEventListener('hashchange', hash)
    return () => window.removeEventListener('hashchange', hash)
  }, [])
  useLayoutEffect(() => {
    const d = document.documentElement.dataset
    d.os = os
    d.theme = theme
    d.density = density
  }, [os, theme, density])
  useLayoutEffect(() => {
    if (scroll.current) scroll.current.scrollTop = 0
    document.title = 'Lite Loop 规范 · ' + title
    const active = document.querySelector('.guide-nav [aria-current="page"]')
    if (!active) return
    const follow = () => active.scrollIntoView({ block: 'nearest', inline: 'nearest' })
    follow()
    const observer = new ResizeObserver(follow)
    observer.observe(active.parentElement)
    return () => observer.disconnect()
  }, [screen])
  const context = { win: os === 'windows', dark: theme === 'dark', density, jump, checks, setChecks }
  return (
    <div class="guide">
      <aside class="guide-nav">
        <button onClick={() => jump(0)} class="guide-brand">
          <Logo size={33} />
          <span>Lite Loop</span>
        </button>
        <div class="guide-cap">
          界面与交互规范 <span>{tokens.revision}</span>
        </div>
        <nav aria-label="规范章节">
          {nav.map(([id, name, n], i) => (
            <Fragment key={id}>
              {[0, 5, 8].includes(i) && <small>{{ 0: '产品体验', 5: '设计系统', 8: '交付参考' }[i]}</small>}
              <a
                class={i === screen ? 'here' : ''}
                href={'#' + id}
                aria-current={i === screen ? 'page' : undefined}
              >
                <I n={n} size={17} />
                {name}
              </a>
            </Fragment>
          ))}
        </nav>
        <div class="guide-status">
          <I n="book" size={15} />
          Loop {sample.version}
        </div>
      </aside>
      <main class="guide-main" ref={scroll}>
        <div class="guide-strip">
          <div class="guide-tool">
            <h1 class="guide-heading">{title}</h1>
            <div class="grow" />
            <Segments
              value={os}
              onChange={choose}
              label="平台预览"
              values={[
                ['mac', 'macOS'],
                ['windows', 'Windows'],
              ]}
            />
            <Segments
              value={density}
              onChange={resize}
              label="密度预览"
              values={[
                ['normal', '舒适'],
                ['compact', '紧凑'],
              ]}
            />
            <IconButton
              label={theme === 'dark' ? '切换浅色' : '切换深色'}
              icon={theme === 'dark' ? 'moon' : 'sun'}
              onClick={() => change(theme === 'dark' ? 'light' : 'dark')}
            />
            <Open main>打开工作台</Open>
          </div>
        </div>
        <article class="guide-content" key={key}>
          <Content {...context} />
          <footer class="guide-foot">
            <span>
              {screen > 0 && (
                <button onClick={() => jump(screen - 1)}>
                  <I n="left" size={15} />
                  {nav[screen - 1][1]}
                </button>
              )}
            </span>
            <button onClick={() => jump((screen + 1) % nav.length)}>
              {screen === nav.length - 1 ? '返回总览' : nav[screen + 1][1]}
              <I n="right" size={15} />
            </button>
          </footer>
        </article>
      </main>
    </div>
  )
}
render(<Reference />, document.getElementById('app'))

import { followView } from './follow.js'
import {
  h,
  Fragment,
  I,
  IconButton,
  moveRow,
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
  usePageValue,
  TabStrip,
  useRef,
} from './ui.jsx'
import {
  short,
  uniqueRepo,
  scopeOptions,
  bucket,
  includes,
  titleFor,
  tag,
  sessionText,
  unitName,
  duration,
  usd,
  later,
  isFollow,
  inInbox,
} from '../prototype/model.js'
import { capacity, limitText } from './capacity.js'
import { sessionChoice } from './scope.js'
import { consequences } from './directory.js'
import { catalog, commands, configItems, replacementFor, isReplacement } from './capabilities.js'
export { catalog, commands }
const isWrite = (c) => c.kind?.startsWith('会')
const layerNames = { personal: '个人', repo: '工程', registration: '本机登记' }
const exampleNames = { help: '只显示用法', preview: '预览', read: '只读查询' }

function FieldReference({ fields }) {
  return (
    <div class="stack">
      <b>字段与默认值</b>
      {configItems.map(f => {
        const row = fields[f.key]
        const range = row?.type === 'number' ? (row.max == null ? '≥ ' + row.min : row.min + ' 至 ' + row.max)
          : row?.values?.join(' / ')
        return (
          <details key={f.key}>
            <summary>{f.label} · {f.key}</summary>
            {row ? (
              <div class="stack g8">
                <span>{row.layers.map(l => layerNames[l]).join(' / ')} · 默认 {JSON.stringify(row.default)}</span>
                <small>{[range, row.constraint, row.lock, row.nullable && '空值表示' + row.null, row.remove]
                  .filter(Boolean).join('。')}</small>
              </div>
            ) : <small>本机字段未核实</small>}
          </details>
        )
      })}
    </div>
  )
}
export function ToolBody({ a, c }) {
  const directory = a.data.directory
  const tool = directory?.tools[c.route]
  const supportsScope = /^loop (status|next|patrol|retro metrics) /.test(c.cmd) && !c.cmd.endsWith('--help')
  const global = /^loop (reconcile|doctor|help) /.test(c.cmd) && !c.cmd.endsWith('--help')
  const tail = supportsScope ? scopeTail(a.scope) : ''
  return (
    <div class="stack">
      <p>{c.desc}</p>
      {a.scope !== '*' && (tail || global) && (
        <small>{tail ? scopeOptions(a.data).find(([k]) => k === a.scope)?.[1] : '全局查询'}</small>
      )}
      {!__REPLAY__ && (tool ? (
        <div class="stack g8">
          <b>示例{exampleNames[tool.example_effect]} · 实际操作{consequences[tool.effect]}</b>
          <span>{tool.authorization} · {tool.directory}</span>
          <small>恢复建议 · {tool.recovery}</small>
        </div>
      ) : <Note tone="amber">本机尚未核实此入口，仅显示参考用法。</Note>)}
      {isWrite(c) && !tool && (
        <Note tone="amber" icon="shield">
          操作{c.kind}，下方仅提供用法查询。
        </Note>
      )}
      {supportsScope && a.scope !== '*' && !tail ? (
        <Note>当前名称含特殊字符，请切换至单仓后查阅命令。</Note>
      ) : (
        <Code caption={c.cmd.endsWith('--help') ? '查看用法' : c.kind || '只读'} text={c.cmd + tail} />
      )}
      {directory && c.cmd === 'loop config show --json' && <FieldReference fields={directory.fields} />}
    </div>
  )
}
export function Tools({ a }) {
  const [q, search] = usePageValue(a, 'q', ''),
    [cat, select] = usePageValue(a, 'category', a.opts.category || Object.keys(catalog)[0])
  const replacement = replacementFor(q)
  const redirect = a.data.directory?.retired[replacement?.cmd]
  const filtered = replacement
    ? commands.filter((c) => isReplacement(c, replacement))
    : commands.filter((c) =>
        q ? includes([c.name, c.cmd, c.desc, c.category, a.data.directory?.tools[c.route]?.recovery].join(' '), q)
          : c.category === cat
      )
  return (
    <div class="stack g20">
      <div class="wrap between">
        <label class="inputWithI">
          <I n="search" />
          <input
            type="search"
            aria-label="搜索工具"
            placeholder="搜索动作、模板、方法或命令"
            value={q}
            onInput={(e) => search(e.currentTarget.value)}
          />
        </label>
        <div class="wrap g8">
          {__REPLAY__ && <a class="btn ghost" href="../spec/index.html">
            设计规范 <I n="upRight" size={15} />
          </a>}
          <Button icon="monitor" cl="outline" onClick={() => a.modal('appearance')}>
            外观与快捷键
          </Button>
        </div>
      </div>
      <div class="tool-layout">
        <nav>
          {Object.keys(catalog).map((k) => (
            <button
              class={cat === k && !q ? 'on' : ''}
              onClick={() => {
                select(k)
                search('')
              }}
              key={k}
            >
              {k}
            </button>
          ))}
        </nav>
        <div class="stack g12">
          <h2>
            {q ? '匹配结果' : cat} <span class="count">{filtered.length}</span>
          </h2>
          {replacement && (
            <Note tone="amber">
              <b>{replacement.cmd} 已停用。</b>
              {redirect?.reason || replacement.why}
            </Note>
          )}
          {!filtered.length ? (
            <Empty title="没有匹配的工具" />
          ) : (
            <div class="box rows">
              {filtered.map((c) => (
                <div class="ruleRow" key={c.name}>
                  <button class="fieldline" onClick={() => a.modal('tool', { c })}>
                    <span class="grow">
                      <b>{c.name}</b>
                      <small>{c.desc}</small>
                    </span>
                    <Pill tone={isWrite(c) ? 'amber' : 'muted'}>{c.kind}</Pill>
                    <I n="right" size={15} />
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
const scopeTail = (s) =>
  s === '*' || !/^[\p{L}\p{N}./_ -]+$/u.test(s.slice(2))
    ? ''
    : s.startsWith('g:')
    ? ' --group "' + s.slice(2) + '"'
    : ' --repo "' + s.slice(2) + '"'
export function ScopeCode({ a, cmd, caption }) {
  const tail = scopeTail(a.scope)
  return a.scope !== '*' && !tail ? (
    <Note>当前名称含特殊字符，请切换至单仓后查阅命令。</Note>
  ) : (
    <Code text={cmd + tail} caption={caption} />
  )
}
const actions = {
  open: '开启单元',
  merge: '合入基线',
  ask: '提出问题',
  confirm: '确认',
  stop: '停止会话',
  brief: '生成简报',
  open_session: '启动会话',
  stop_session: '停止会话',
  close: '核对收尾',
  follow: '跟进',
  bell: '交接门铃',
}
function Capacity({ a }) {
  const [expanded, show] = usePageValue(a, 'breakdown', a.opts.expand === true)
  const stats = capacity(a.data)
  const target = useRef(null)
  useLayoutEffect(() => {
    if (expanded && a.opts.quota) target.current?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
  }, [expanded, a.opts.quota])
  return (
    <section class="stack g12">
      <div class="between wrap">
        <h2>全机并发{stats.partial && <small>仅已查范围</small>}</h2>
        <Button cl="ghost" icon="tune" onClick={() => a.config('并发与巡检')}>
          调整上限
        </Button>
      </div>
      <div class="box quota">
        <div class="quota-bar">
          {[
            ['branch', '主线', stats.main, stats.mainLimit],
            ['chat', '群跟进', stats.follow, stats.followLimit],
          ].map(([icon, label, used, limit]) => (
            <div class="quota-count" key={label}>
              <span class="line">
                <I n={icon} size={16} />
                {label}
              </span>
              <span class="line">
                占用 <b>{stats.partial && !used ? '—' : used}</b>
              </span>
              <small>{limit === null ? '不限' : '上限 ' + limitText(limit)}</small>
            </div>
          ))}
          <button class="quota-trigger" aria-expanded={expanded} onClick={() => show(!expanded)}>
            {expanded ? '收起明细' : '按工程组查看'} <I n={expanded ? 'up' : 'down'} size={16} />
          </button>
        </div>
        {expanded && (
          <div class="quota-rows">
            <div class="quota-row quota-head">
              <span>工程组或单仓</span>
              <span>参与的主线需求</span>
              <span>占用 / 上限</span>
            </div>
            {stats.rows.map((row) => (
              <div
                class="quota-row"
                key={row.key}
                aria-current={a.opts.quota === row.key ? 'true' : undefined}
                ref={a.opts.quota === row.key ? target : null}
              >
                <div class="quota-name">
                  <I n={row.key.startsWith('g:') ? 'folder' : 'cube'} size={16} />
                  <b title={row.label}>
                    {row.key.startsWith('g:') ? row.label : uniqueRepo(a.data, row.label)}
                  </b>
                  {row.partial && <small>未查全</small>}
                </div>
                <div class="quota-jobs">
                  {row.jobs.map(({ i, s }) => (
                    <button
                      key={i.issue + '|' + s.unit + '|' + s.attempt}
                      title={i.title + ' · ' + s.unit + ' · 第 ' + s.attempt + ' 次'}
                      onClick={() => a.open(i, 'activity')}
                    >
                      <ProjectMark id={i.repo} size={20} />
                      <span>
                        {uniqueRepo(a.data, i.repo)} #{i.number}
                      </span>
                      <small>
                        · {/^\d/.test(s.unit) ? '阶段 ' : ''}
                        {s.unit}{s.host_only && ' · 仅宿主'}
                      </small>
                    </button>
                  ))}
                  {row.used === 0 && <small>{row.partial ? '暂未查到' : '无主线占用'}</small>}
                </div>
                <div class="quota-amount">
                  {stats.groupLimit > 0 && !row.partial && (
                    <i aria-hidden="true">
                      <u style={{ width: Math.min(100, (100 * row.used) / stats.groupLimit) + '%' }} />
                    </i>
                  )}
                  <span>
                    <small>占用 </small>
                    <b>{row.partial && !row.used ? '—' : row.used}</b> / <small>上限 </small>
                    {limitText(stats.groupLimit)}
                  </span>
                </div>
              </div>
            ))}
            {stats.rows.reduce((n, row) => n + row.used, 0) > stats.main && (
              <p class="small">跨组主线按参与组分别计算，全机计一次。</p>
            )}
          </div>
        )}
      </div>
    </section>
  )
}
function HostEvidence({ a }) {
  const obs = a.data.observation
  if (!obs) return __REPLAY__ ? null : <Note>引擎未提供同轮观测，仅列台账未停会话。</Note>
  const { host } = obs
  if (!host.trusted) {
    return <Note tone="amber">{host.expired ? '宿主快照已过期' : '宿主观测不可用'}，运行状态未知。名额仅计台账未停会话。</Note>
  }
  const extra = obs.occupied.filter(s => s.host_only)
  const issues = new Map(a.data.status.issues.map(i => [i.issue, i]))
  return (
    <div class="box rows">
      <Row name="全机宿主观测" sub={host.updated_at && new Date(host.updated_at).toLocaleString()}>
        {host.fresh_for_stop ? '在停会核验窗口内' : '停会需另行核实'}
      </Row>
      {extra.map(s => (
        <Row key={JSON.stringify([s.issue, s.unit, s.attempt])} name={s.issue} sub={s.unit + ' · 第 ' + s.attempt + ' 次'}>
          <Pill tone="amber">仅宿主占用</Pill>
          <IconButton label="核对会话" icon="right" onClick={() => a.open(issues.get(s.issue), 'activity')} />
        </Row>
      ))}
      {host.unassigned > 0 && <Row name="未归属的运行会话" sub="未匹配本轮需求，不计入占用">{host.unassigned}</Row>}
    </div>
  )
}
export function SessionCandidate({ a, s, repo, detail = false }) {
  const config = sessionChoice(a.data, s)
  if (!config) return <span class="f13 sub">角色未识别</span>
  return (
    <button
      class={'session-pref' + (detail ? ' compact' : '')}
      aria-label={
        '查看' +
        config.label +
        '的配置候选，' +
        config.name +
        (config.extra ? '，另有 ' + config.extra + ' 个候选' : '')
      }
      title={config.label + ' · ' + config.source + ' · ' + config.name}
      onClick={() => a.choose('r:' + repo, 'settings', { tab: '角色模型', highlight: config.key })}
    >
      <span>
        <b>{config.label}</b>
        <span>
          {config.name}
          {config.extra > 0 && <em> +{config.extra}</em>}
        </span>
      </span>
      <I n="right" size={14} />
    </button>
  )
}
function SessionList({ a }) {
  const { sessions } = a.view
  const [mode, setMode] = usePageValue(a, 'running-kind', 'all')
  const follow = sessions.filter(isFollow).length
  const selected =
    mode === 'all' ? sessions : sessions.filter((s) => (mode === 'follow' ? isFollow(s) : !isFollow(s)))
  return (
    <>
      <div class="between wrap">
        <div class="line wrap g12">
          <h2>
            {a.data.observation ? '台账未停' : '当前会话'} <span class="count">{sessions.length}</span>
          </h2>
          {follow > 0 && (
            <Segments
              values={[
                ['all', '全部'],
                ['main', '主线 ' + (sessions.length - follow)],
                ['follow', '群跟进 ' + follow],
              ]}
              value={mode}
              onChange={setMode}
              label="会话类型"
            />
          )}
        </div>
        <div class="line wrap g8">
          <Button cl="ghost" icon="cpu" onClick={() => a.config('角色模型')}>
            角色模型
          </Button>
          <Button icon="tune" cl="outline" onClick={() => a.config('并发与巡检')}>
            调整并发
          </Button>
        </div>
      </div>
      {selected.length ? (
        <div class="session-list" onKeyDown={(e) => moveRow(e, '.session-link')}>
          <div class="session-grid session-head" aria-hidden="true">
            <span>需求与会话</span>
            <span>当前角色配置</span>
            <span>会话状态</span>
          </div>
          {selected.map((s, k) => {
            const [label, tone] = sessionText(s, s.i.run === 'off')
            return (
              <div
                class="session-grid session-item"
                key={s.i.issue + '|' + s.unit + '|' + s.attempt + '|' + k}
              >
                <button class="session-link" onClick={() => a.open(s.i, 'activity')}>
                  <ProjectMark id={s.i.repo} size={28} />
                  <span class="grow">
                    <b>{s.i.title}</b>
                    <small>
                      {titleFor(s.i)} · {[...new Set([s.session, s.unit].filter(Boolean))].join(' ')}
                      {s.attempt ? ' · 第 ' + s.attempt + ' 次' : ''}
                    </small>
                  </span>
                </button>
                <div class="session-model">
                  <SessionCandidate a={a} s={s} repo={s.i.repo} />
                </div>
                <button
                  class="session-state"
                  aria-label={titleFor(s.i) + ' ' + label + '，会话详情'}
                  onClick={() => a.open(s.i, 'activity')}
                >
                  <Pill tone={tone}>{label}</Pill>
                  <I n="right" size={14} />
                </button>
              </div>
            )
          })}
        </div>
      ) : (
        <Empty icon="run" title={mode === 'all' ? '暂无会话' : '暂无主线会话'} />
      )}
    </>
  )
}
export function Run({ a }) {
  const [tab, set] = usePageValue(a, 'tab', a.opts.tab || '会话'),
    { live, repos } = a.view
  const pending = live.flatMap((i) => (i.pending_actions || []).map((w) => ({ ...w, i })))
  const waits = live.flatMap((i) => (i.waiting || []).map((w) => ({ ...w, i })))
  const flags = live.filter((i) => inInbox(i, '有阻塞')),
    follow = live.filter(
      (i) =>
        i.follow || i.history?.follow?.group || i.plan?.follow_group || i.history?.follow?.active ||
        i.history?.follow?.summaries_count ||
        i.history?.follow?.commitments_count
    )
  const intervals = [...new Set(repos.map((p) => p.config?.effective?.patrol?.interval_minutes ?? null))]
  const interval =
    intervals.length === 1 && intervals[0] !== null
      ? intervals[0] + ' 分钟'
      : intervals.length > 1
      ? '按工程'
      : '未采集'
  const displaySource = (obj, key, yes, no) =>
    typeof obj?.[key] === 'boolean' ? (obj[key] ? yes : no) : '未采集'
  return (
    <div class="stack g20">
      <TabStrip label="运行分类">
        {['会话', '调度与排队', '巡检与对账', '群跟进'].map((t) => (
          <button key={t} aria-pressed={tab === t} onClick={() => set(t)}>
            {t}
          </button>
        ))}
      </TabStrip>
      {tab === '会话' && (
        <>
          <SessionList a={a} />
          <HostEvidence a={a} />
          <Button icon="book" cl="ghost" onClick={() => a.go('tools', { category: '调度与交付' })}>
            认领、简报、回执与停会
          </Button>
        </>
      )}
      {tab === '调度与排队' && (
        <>
          <Capacity a={a} />
          <HostEvidence a={a} />
          <h2>
            待执行动作 <span class="count">{pending.length}</span>
          </h2>
          {a.data.status.incomplete_repos.length > 0 && (
            <Note tone="amber">有仓库未查全。启用并发上限时，暂停启动新会话。</Note>
          )}
          {pending.length ? (
            <div class="box rows">
              {pending.map((w, k) => (
                <Row key={k} name={w.i.title} sub={titleFor(w.i)}>
                  <span>{w.type === '开会话' ? '本轮候选 · ' + w.unit + ' · 尚未启动'
                    : actions[w.type || w.kind] || w.type || w.kind || '查看动作'}</span>
                  <IconButton label="查看待办" icon="right" onClick={() => a.open(w.i, 'deal')} />
                </Row>
              ))}
            </div>
          ) : null}
          <h2>
            等待事项 <span class="count">{waits.length}</span>
          </h2>
          {waits.length > 0 && (
            <div class="box rows">
              {waits.map((w, k) => (
                <Row key={k} name={w.i.title} sub={titleFor(w.i) + (w.why ? ' · ' + w.why : '')}>
                  <Pill tone={w.on === '用户' ? 'amber' : 'muted'}>
                    {w.why?.startsWith('等名额') ? w.unit + ' · 排队' : '等' + w.on}
                  </Pill>
                  <IconButton label={'查看 ' + w.i.title} icon="right" onClick={() => a.open(w.i, 'deal')} />
                </Row>
              ))}
            </div>
          )}
          <ScopeCode a={a} caption="复查即时动作" cmd="loop next --json" />
        </>
      )}
      {tab === '巡检与对账' && (
        <>
          <div class="between wrap">
            <h2>巡检状态</h2>
            <Button
              icon="tune"
              cl="outline"
              onClick={() => a.go('settings', { tab: '并发与巡检', highlight: 'patrol.interval_minutes' })}
            >
              调整巡检
            </Button>
          </div>
          <div class="rows box">
            <Row name="全局巡检信号">
              {displaySource(a.data.status.summary, 'patrol_needed', '需要巡检', '当前无需巡检')}
            </Row>
            <Row name="全局调度">{displaySource(a.data.status.summary, 'idle', '当前空闲', '尚有活动')}</Row>
            <Row name={a.data.observation ? '本次查询的巡检间隔' : '巡检间隔'}>
              <button
                class="link"
                onClick={() =>
                  a.go('settings', {
                    tab: '并发与巡检',
                    highlight: 'patrol.interval_minutes',
                    compare: intervals.length > 1,
                  })
                }
              >
                {a.data.observation ? a.data.observation.patrol_interval_minutes + ' 分钟' : interval} <I n="right" size={15} />
              </button>
            </Row>
            <Row name="本范围阻塞与待对账">
              {flags.length} 条需求
              <Button cl="sm" onClick={() => a.go('inbox', { filter: '有阻塞' })}>
                核对待办
              </Button>
            </Row>
            {a.data.observation ? (
              <Row name="本范围待我处理">
                <Button cl="sm" onClick={() => a.go('inbox', { filter: '全部' })}>{a.view.todo.length} 条需求</Button>
              </Row>
            ) : <Row name="最近巡检">未采集</Row>}
          </div>
          <HostEvidence a={a} />
          {waits.filter(w => w.on === '巡检').map((w, k) => (
            <Row key={k} name={w.i.title} sub={w.why}>
              <Button cl="sm" onClick={() => a.open(w.i, 'activity')}>核对会话</Button>
            </Row>
          ))}
          <ScopeCode a={a} caption="预览巡检" cmd="loop patrol --dry-run --json" />
          <Code caption="全局只读对账 · 写日志、正文、会话、基线和工作树" text="loop reconcile --json" />
          <Button cl="outline" onClick={() => a.go('tools', { category: '巡检与恢复' })}>
            查看异常恢复入口
          </Button>
        </>
      )}
      {tab === '群跟进' && (
        <>
          <div class="between wrap">
            <h2>
              跟进记录 <span class="count">{follow.length}</span>
            </h2>
            <Button cl="outline" icon="tune" onClick={() => a.config('群跟进')}>
              时段与频率
            </Button>
          </div>
          {follow.length ? (
            <div class="rows box">
              {follow.map((i) => {
                const f = followView(i, a.stale)
                return (
                  <Row key={i.issue} name={i.title} sub={[titleFor(i), f.group, '本次选择 ' + f.requested].join(' · ')}>
                    <span title={f.reason}>{f.state}</span>
                    <Button cl="sm" onClick={() => a.open(i, 'activity')}>
                      摘要 {f.summaries} · 承诺记录 {f.commitments} <I n="right" size={14} />
                    </Button>
                  </Row>
                )
              })}
            </div>
          ) : (
            <Empty icon="chat" title="当前范围暂无跟进记录" />
          )}
          <Button icon="chat" cl="outline" onClick={() => a.go('tools', { category: '群跟进' })}>
            群跟进工具
          </Button>
        </>
      )}
    </div>
  )
}
export function MetricRows({ i }) {
  const c = i?.cost_breakdown,
    d = i?.duration_breakdown
  const costKeys = ['有效交付', '审稿返工', '控制面'],
    timeKeys = ['有效施工', '审稿返工', '控制面调度', '外部 CI 与人工等待']
  const control = d?.控制面调度
  const windowLabel = typeof control?.window_seconds === 'number' ? '窗口 ' + duration(control.window_seconds) + ' · ' : ''
  const times = timeKeys.map((name) => ({
    name,
    seconds: name === '控制面调度' ? control?.active_seconds ?? control?.seconds : d?.[name]?.seconds,
  }))
  const max = Math.max(0, ...times.map(({ seconds }) => Number(seconds) || 0))
  return (
    <div class="stack g12">
      <div class="box rows">
        {costKeys.map((k) => (
          <Row
            name={k}
            sub={
              typeof c?.[k]?.total_tokens === 'number'
                ? c[k].total_tokens.toLocaleString() + ' 词元'
                : '词元未提供'
            }
          >
            {usd(c?.[k]?.cost_usd)}
          </Row>
        ))}
        <Row name="总成本">
          <b>{usd(c?.total?.cost_usd)}</b>
        </Row>
      </div>
      <div class="box rows">
        {times.map(({ name, seconds }) => (
          <Row name={name} sub={name === '控制面调度' ? windowLabel + '静默空窗 ' + duration(control?.silent_idle_seconds) : null}>
            {max > 0 && typeof seconds === 'number' && (
              <span class="bar">
                <i style={{ width: Math.round((seconds / max) * 100) + '%' }} />
              </span>
            )}
            {duration(seconds)}
          </Row>
        ))}
      </div>
    </div>
  )
}

import { CopyText } from './reader.jsx'
import {
  h,
  Fragment,
  I,
  Button,
  ButtonSelect,
  Segments,
  Pill,
  ProjectMark,
  Empty,
  Note,
  usePageValue,
  useEffect,
  useLayoutEffect,
  useRef,
} from './ui.jsx'
import { uniqueRepo, short, presets, confirmNames, gateNames } from '../prototype/model.js'
import { personalContext, routeValue, flowStops, tierKeys, draftKey, builtIn } from './scope.js'
import { capacity, limitText } from './capacity.js'
import { fileEntry } from '../prototype/preferences.js'

const descriptions = {
  'confirm.承接': '承接前由你确认目标和范围。',
  'confirm.需求设计': '设计完成后，等你确认方案和测试期望。',
  'confirm.确认开工': '路线确定后，开工时间由你决定。',
  'confirm.合并进基线': '阶段成果合入需求基线前需你确认。',
  'confirm.合并主分支': '即使允许代合，每次合入主分支仍需单独授权。',
  'gates.进入需求规划': '承接完成后暂停，等你确认再规划。',
  'gates.进入阶段交付': '第一段交付开始前暂停。',
  'gates.进入环境验证': '交付完成后暂停，等你安排验证环境。',
  'gates.进入上线准备': '验证结束后暂停，等你安排上线时间。',
  review_limit: '每个单元独立计数。达到上限仍有阻断项时暂停。',
  retro: '本单安排收尾复盘，跨需求盘点另计。',
  prod_verify: '安排上线后验证，结果以环境证据为准。',
  'concurrency.max_mainline_sessions': '本机所有工程共用。跨仓主线只占一个名额。',
  'concurrency.max_group_mainline_sessions': '跨组主线在每个参与组各占一个名额，未分组工程单独计算。',
  'concurrency.max_follow_sessions': '跟进不占主线名额。有上限时，满额后新跟进排队。',
  'patrol.interval_minutes': '巡检的预期间隔，实际执行时间以运行记录为准。',
  'patrol.stale_minutes': '超过此时长仍无进展时，结合等待状态判断是否提醒。',
  'patrol.grace_seconds': '新会话启动后，留给状态同步的时间。',
  'patrol.ci_pending_grace_seconds': '提交后，等待检查首次上报的宽限时间。',
  'patrol.bell_reminder_minutes': '同一事项再次提醒管理会话的间隔。',
  'patrol.user_wait_reminder_hours': '持续等你确认时的提醒间隔。',
  'patrol.max_turns': '达到此轮数时提醒检查是否需要交接。',
  'patrol.context_pct': '管理会话达到此用量时提醒交接。',
  'patrol.unit_context_pct': '单元会话的交接提醒阈值，留空可取消单独设置。',
  'follow.poll_interval_minutes': '已启动的跟进按跟进记录、需求路线依次取值，均未指定时为 15 分钟。',
  'follow.work_hours': '跟进只在设定时段内进行。',
  'follow.workdays_only': '仅在工作日跟进，需先为该需求绑定群。',
}
const automatic = {
  'confirm.承接': '承接时直接核对范围与风险，未定的取舍仍会询问。',
  'confirm.需求设计': '设计和测试期望就绪后即可继续。',
  'confirm.确认开工': '满足开工条件后即可启动。',
  'confirm.合并进基线': '检查通过后可合入基线，合入主分支仍需确认。',
  'gates.进入需求规划': '承接完成后直接进入规划。',
  'gates.进入阶段交付': '满足规划与开工条件后直接交付。',
  'gates.进入环境验证': '交付完成后直接进入环境验证。',
  'gates.进入上线准备': '验证完成后直接进入上线准备。',
  retro: '跳过本单收尾复盘，跨需求盘点另计。',
  prod_verify: '不安排上线后验证，保留上线前检查。',
  'follow.workdays_only': '周末也跟进，需先为该需求绑定群。',
}
export function FocusPanel({ a, p, kit, f, tier = '', route = false }) {
  if (!f) return null
  const { get, source, raw, display, cs, cardEdit } = kit
  const shown = routeValue(p, f.key, tier)
  const own = fileEntry(p, f, '个人', source(p, f), get(p, f))
  const fixed = source(p, f) === '工程'
  const differing = a.data.repos.filter((r) => r.config.ok && source(r, f) === '工程')
  const locked = f.lock,
    isSingle = !p.isBase
  const canProject = isSingle && !f.only
  const personalDraft = a.edits[draftKey(p, '个人', f.key)]
  const projectDraft = canProject && a.edits[draftKey(p, '工程', f.key)]
  const draft = personalDraft || projectDraft
  const primary = canProject && (!personalDraft || projectDraft) ? '工程' : '个人'
  const secondary = primary === '个人' ? '工程' : '个人'
  const actionLabel = (layer) =>
    layer === '工程'
      ? projectDraft
        ? '继续调整工程设置'
        : '调整工程设置'
      : personalDraft
      ? '继续调整个人默认'
      : primary === '个人'
      ? '调整个人默认'
      : '改个人默认'
  const value = raw(shown.value, f)
  const displayValue = f.key.startsWith('confirm.')
    ? { 开: '需确认', 关: '免确认' }[shown.value] || value
    : f.key.startsWith('gates.')
    ? { 停: '暂停', 自动: '自动进入' }[shown.value] || value
    : value
  const definition =
    (['关', '自动', false].includes(shown.value) && automatic[f.key]) || descriptions[f.key] || f.help
  const valid = shown.source !== '未核实' && shown.value !== undefined
  const standard = builtIn(a.data, f.key)
  const layers = [
    ...(tier
      ? [
          [
            tier,
            tier + '预设',
            raw(f.key === 'prod_verify' ? false : presets[tier][tierKeys.indexOf(f.key)], f),
          ],
        ]
      : standard !== undefined || shown.source === '内置'
      ? [['内置', '内置默认', raw(standard, f)]]
      : []),
    ['个人', '个人偏好', own ? raw(own.value, f) : !valid ? '未核实' : '未设置'],
    ...(isSingle && !f.only
      ? [['工程', uniqueRepo(a.data, p.id), fixed ? display(p, f) : valid ? '继承' : '未核实']]
      : []),
  ]
  const detail = useRef(null)
  useEffect(() => {
    if (a.returning || !a.opts.highlight || !detail.current || a.opts.highlight !== f.key) return
    const panel = detail.current
    if (panel.getBoundingClientRect().top > innerHeight - 260) panel.scrollIntoView({ block: 'start' })
    panel.focus({ preventScroll: true })
  }, [a.opts])
  return (
    <section class="box decision-panel" ref={detail} tabIndex={-1} aria-label={'当前选择 · ' + f.label}>
      <div class="between wrap">
        <h2>{f.label}</h2>
        {draft ? (
          <button class="link" onClick={() => a.modal('preview')}>
            有草稿 · 查看
          </button>
        ) : locked ? (
          <Pill icon="lock" tone="muted">
            不可关闭
          </Pill>
        ) : tier ? (
          <Pill tone="blue">{tier} · 新路线试算</Pill>
        ) : null}
      </div>
      {definition && <p>{definition}</p>}
      {f.kind === 'texts' &&
        (valid ? (
          <div class="probe-list">
            {shown.value.length ? (
              shown.value.map((text, n) => (
                <div key={n} class="probe-text">
                  <span>{n + 1}</span>
                  <p>{text}</p>
                </div>
              ))
            ) : (
              <p class="small">未配置额外提示。</p>
            )}
          </div>
        ) : (
          <p class="small">本次未采集完整正文。读取完整正文后可预览调整。</p>
        ))}
      <div class="decision-sources">
        {layers.map(([code, name, original]) => {
          const live = valid && code === shown.source
          return (
            <div key={code} class={'decision-source' + (live ? ' effective' : '')}>
              <span>
                {name}
                {live && (
                  <span class="on-layer">
                    <I n="ok" size={14} />
                    {tier ? '试算' : '生效'}
                  </span>
                )}
              </span>
              <b>{live ? displayValue : original}</b>
            </div>
          )
        })}
      </div>
      {f.key === 'follow.mode' && (!valid || !p.isBase || !a.data.directory?.fields[f.key]) ? (
        <small>{!a.data.directory?.fields[f.key] ? '当前引擎未提供执行方式设置' : !valid ? '未读取个人设置' : '仅可在个人默认设置中修改'}</small>
      ) : !locked && (valid || f.kind !== 'texts') && (
        <div class="wrap g8">
          <Button cl="primary" icon="edit" onClick={() => cardEdit(a, p, f, primary, tier)}>
            {actionLabel(primary)}
          </Button>
          {canProject && (
            <Button cl="outline" onClick={() => cardEdit(a, p, f, secondary, tier)}>
              {actionLabel(secondary)}
            </Button>
          )}
          {p.isBase && !f.only && (
            <ButtonSelect
              label="选择工程单独调整"
              value=""
              options={[['', '调整指定工程'], ...a.view.repos.map((r) => [r.id, uniqueRepo(a.data, r.id)])]}
              onChange={(id) => {
                const target = a.view.repos.find((r) => r.id === id)
                if (target) cardEdit(a, target, f, '工程', tier)
              }}
            />
          )}
        </div>
      )}
      {p.isBase && !f.only && differing.length > 0 && (
        <div class="decision-exceptions">
          <small>{differing.length} 个工程已固定此项</small>
          {differing.map((r) => (
            <button
              key={r.id}
              onClick={() => a.choose('r:' + r.id, 'settings', { tab: f.tab, highlight: f.key, tier })}
            >
              <ProjectMark id={r.id} size={19} />
              <span class="clip">{uniqueRepo(a.data, r.id)}</span>
              <b>{display(r, f)}</b>
              <I n="right" size={14} />
            </button>
          ))}
        </div>
      )}
      {isSingle && fixed && (p.config.same_value?.includes(f.key) || own?.note === '工程同值') && <small>工程已固定同值，不跟随个人偏好变化。</small>}
      <div class="between detail-source wrap">
        <CopyText showKey text={f.key} label={'复制字段名 ' + f.key} />
        {own || fixed ? (
          <button
            class="link"
            onClick={() =>
              a.go('settings', {
                tab: '文件与覆盖',
                expandFile: fixed ? '工程' : '个人',
                documentRepo: fixed ? p.id : undefined,
                raw: true,
                readTerm: f.key.split('.').at(-1),
              })
            }
          >
            查看原文
            <I n="right" size={13} />
          </button>
        ) : null}
      </div>
    </section>
  )
}
const stages = [
  ['承接', ['confirm.承接']],
  ['规划', ['gates.进入需求规划', 'confirm.需求设计', 'confirm.确认开工']],
  ['交付', ['gates.进入阶段交付', 'confirm.合并进基线', 'review_limit']],
  ['验证', ['gates.进入环境验证']],
  ['上线', ['gates.进入上线准备', 'confirm.合并主分支', 'prod_verify']],
  ['收尾', ['retro']],
]
const shortLabel = {
  'confirm.承接': '承接范围',
  'confirm.需求设计': '需求设计',
  'confirm.确认开工': '开工',
  'confirm.合并进基线': '合入基线',
  'confirm.合并主分支': '合主分支',
  review_limit: '审稿',
  prod_verify: '上线后验证',
  retro: '本单复盘',
}
export function Process({ a, p, kit }) {
  const { configItems, raw } = kit
  const [tier, selectTier] = usePageValue(a, 'route-tier', a.opts.tier || '')
  const [key, select] = usePageValue(
    a,
    'process-key',
    a.opts.highlight ||
      (p.config.sources['gates.进入环境验证'] === '工程' ? 'gates.进入环境验证' : 'confirm.需求设计')
  )
  const [filter, setFilter] = usePageValue(a, 'route-filter', false)
  const selected = configItems.find((f) => f.key === key)
  const stops = flowStops(p, tier)
  const stopKeys = stops.confirm.concat(stops.gate)
  const header = p.isBase ? '我的默认流程' : uniqueRepo(a.data, p.id) + ' 的流程'
  function changeTier(v) {
    selectTier(v)
    setFilter(false)
  }
  function choose(k) {
    select(k)
    const el = document.querySelector('.decision-panel')
    if (el && el.getBoundingClientRect().top > innerHeight - 120) el.scrollIntoView({ block: 'nearest' })
  }
  return (
    <div class="stack g12">
      <div class="between wrap">
        <div class="line g12">
          <h2>{header}</h2>
          <span class="sub f13">
            {stops.confirm.length} 处确认 ·{' '}
            {stops.gate.length ? stops.gate.length + ' 个阶段入口暂停' : '各阶段自动衔接'}
          </span>
        </div>
        <div class="wrap g8">
          <Segments
            label="流程依据"
            value={tier}
            values={['', ...Object.keys(presets)].map((t) => [t, t || '当前偏好'])}
            onChange={changeTier}
          />
        </div>
      </div>
      <div class="decision-grid">
        <section class="box journey">
          <div class="between wrap journey-head">
            <div class="line g12">
              <span>
                <i class="pause-dot" />
                等确认
              </span>
              <span>
                <i class="pause-dot gate" />
                入口暂停
              </span>
              <span>
                <i class="pause-dot auto" />
                自动通过
              </span>
            </div>
            <button
              class={'choice ' + (filter ? 'chosen' : '')}
              aria-pressed={filter}
              onClick={() => {
                setFilter(!filter)
                if (!filter && !stopKeys.includes(key) && stopKeys.length) select(stopKeys[0])
              }}
            >
              只看停点
            </button>
          </div>
          <div class="route-stages">
            {stages.map(([name, keys], n) => {
              const line = filter ? keys.filter((k) => stopKeys.includes(k)) : keys
              if (!line.length) return null
              return (
                <div class="stage-step" key={name}>
                  <span class="stage-caption">
                    <span>{String(n + 1).padStart(2, '0')}</span>
                    <b>{name}</b>
                  </span>
                  <div class="stage-buttons">
                    {line.map((k) => {
                      const f = configItems.find((v) => v.key === k),
                        result = routeValue(p, k, tier)
                      const gate = k.startsWith('gates.'),
                        confirm = k.startsWith('confirm.'),
                        ask = stopKeys.includes(k)
                      const label = gate ? '进入前' : shortLabel[k]
                      const value =
                        result.value === undefined
                          ? '待核实'
                          : gate
                          ? ask
                            ? '停'
                            : '自动'
                          : confirm
                          ? ask
                            ? '确认'
                            : '免确认'
                          : raw(result.value, f)
                      const state = ask ? (gate ? 'gate' : 'pause') : confirm || gate ? 'auto' : 'plain'
                      const draft = a.edits[draftKey(p, '个人', k)] || a.edits[draftKey(p, '工程', k)]
                      return (
                        <button
                          key={k}
                          class={'node ' + state}
                          title={f.label + ' · ' + value}
                          aria-label={f.label + '，' + value}
                          aria-pressed={k === key}
                          onClick={() => choose(k)}
                        >
                          {f.lock ? (
                            <I n="lock" size={13} />
                          ) : state !== 'plain' ? (
                            <i class={'pause-dot ' + state} />
                          ) : null}
                          {label} <span>{value}</span>
                          {draft && <i class="draft-dot" />}
                        </button>
                      )
                    })}
                  </div>
                </div>
              )
            })}
          </div>
        </section>
        <FocusPanel {...{ a, p, kit, tier }} route f={selected} />
      </div>
    </div>
  )
}

const frequencies = [
  [
    'caps',
    '并发名额',
    [
      'concurrency.max_mainline_sessions',
      'concurrency.max_group_mainline_sessions',
      'concurrency.max_follow_sessions',
    ],
  ],
  [
    'pace',
    '巡检节奏',
    ['patrol.interval_minutes', 'patrol.grace_seconds', 'patrol.ci_pending_grace_seconds'],
  ],
  [
    'notify',
    '提醒规则',
    ['patrol.stale_minutes', 'patrol.user_wait_reminder_hours', 'patrol.bell_reminder_minutes'],
  ],
  ['transfer', '会话交接', ['patrol.context_pct', 'patrol.unit_context_pct', 'patrol.max_turns']],
]
function Meter({ used, limit }) {
  const parts = Number.isInteger(limit) && limit > 0 && limit <= 16
  return (
    <span class={'meter ' + (used >= limit && limit != null ? 'near' : '')} aria-hidden="true">
      {parts ? (
        Array.from({ length: limit }, (_, n) => <i key={n} class={n < used ? 'full' : ''} />)
      ) : (
        <i class="track">
          <span style={{ width: limit ? Math.min(100, (used / limit) * 100) + '%' : '0%' }} />
        </i>
      )}
    </span>
  )
}
function CapacityRows({ a, p, kit, fields, choose, selected }) {
  const stats = capacity(a.data)
  const [opened, expand] = usePageValue(a, 'config-caps-open', false)
  const countByGroup = stats.rows.filter((row) => row.used)
  const peak = Math.max(0, ...stats.rows.map((r) => r.used))
  const values = [
    [stats.main, stats.mainLimit, '主线'],
    [peak, stats.groupLimit, '组内最高'],
    [stats.follow, stats.followLimit, '群跟进'],
  ]
  return (
    <section class="box capacity-seat">
      <div class="between wrap">
        <h3>全机登记的会话</h3>
        <small>{stats.partial ? '已查到 / 上限' : '占用 / 上限'}</small>
      </div>
      {fields.map((f, index) => {
        const [occupied, limit] = values[index]
        return (
          <button
            key={f.key}
            class="seat-line"
            aria-pressed={selected === f.key}
            onClick={() => choose(f.key)}
          >
            <span class="between">
              <span>
                <b>
                  {f.label}
                  {index === 1 ? ' · 最高组' : ''}
                </b>
              </span>
              <span>
                <b>{stats.partial ? (occupied ? '≥' + occupied : '—') : occupied}</b> / {limitText(limit)}{' '}
                <I n="right" size={14} />
              </span>
            </span>
            {limit != null && <Meter used={occupied} limit={limit} />}
            {index === 1 && peak > 0 && (
              <span class="peak-groups">
                {countByGroup
                  .filter((row) => row.used === peak)
                  .map((row) => short(row.label))
                  .join('、')}
              </span>
            )}
          </button>
        )
      })}
      <button class="group-open" onClick={() => expand(!opened)} aria-expanded={opened}>
        <b>各组主线占用</b>
        <span>
          {stats.rows.length} 组 <I n={opened ? 'up' : 'down'} size={14} />
        </span>
      </button>
      {opened && (
        <div class="cap-groups">
          {stats.rows.map((row) => (
            <div class="cap-group" key={row.key}>
              <div class="between">
                <span>{short(row.label)}</span>
                <b>
                  {row.partial && row.used === 0
                    ? '未查全'
                    : row.used +
                      ' / ' +
                      limitText(stats.groupLimit) +
                      (row.partial ? ' · 未查全' : '')}
                </b>
              </div>
              {row.jobs.map(({ i, s }, n) => (
                <button class="line" key={n} onClick={() => a.open(i, 'activity')}>
                  <span class="clip">
                    #{i.number}　{i.title}
                  </span>
                  <small>{s.unit}</small>
                </button>
              ))}
            </div>
          ))}
        </div>
      )}
      <button class="link f13" onClick={() => a.go('runtime')}>
        去看在跑的会话
        <I n="arrow" size={14} />
      </button>
    </section>
  )
}
export function Limits({ a, p, kit }) {
  const [key, setKey] = usePageValue(
    a,
    'patrol-field',
    frequencies.some((row) => row[2].includes(a.opts.highlight)) ? a.opts.highlight : frequencies[0][2][0]
  )
  const [section, title, keys] = frequencies.find((row) => row[2].includes(key))
  const fields = keys.map((k) => kit.configItems.find((f) => f.key === k))
  const caps = section === 'caps',
    current = caps ? personalContext(a.data) : p
  const choose = (k) => setKey(k)
  const select = (which) => choose(frequencies.find((r) => r[0] === which)[2][0])
  const interval = p.config.effective.patrol?.interval_minutes
  const field = fields.find((f) => f.key === key)
  return (
    <div class="stack g12">
      <div class="between wrap">
        <Segments
          label="并发和巡检任务"
          values={frequencies.map(([k, t]) => [k, t])}
          value={section}
          onChange={select}
        />
        <small class="line">
          <I n={current.isBase ? 'monitor' : 'folder'} size={15} />
          {caps ? '本机共用' : current.isBase ? '我的默认设置' : uniqueRepo(a.data, p.id)}
        </small>
      </div>
      <div class="decision-grid">
        {caps ? (
          <CapacityRows {...{ a, p: current, kit, fields, choose, selected: key }} />
        ) : (
          <section class="box schedule-lines">
            <div class="between">
              <h3>{title}</h3>
              <small>当前偏好</small>
            </div>
            {fields.map((f) => (
              <button
                key={f.key}
                class="cadence-row"
                aria-pressed={key === f.key}
                onClick={() => choose(f.key)}
              >
                <span class="pace-icon">
                  <I
                    n={
                      f.key.endsWith('interval_minutes')
                        ? 'repeat'
                        : section === 'transfer'
                        ? 'chart'
                        : section === 'notify'
                        ? 'inbox'
                        : 'clock'
                    }
                    size={18}
                  />
                </span>
                <span>
                  <b>{f.label}</b>
                </span>
                <strong>{kit.display(p, f)}</strong>
                <I n="right" size={14} />
              </button>
            ))}
            {section === 'pace' && Number.isFinite(interval) && (
              <div class="pace-diagram">
                <div class="between">
                  <h3>巡检间隔示意</h3>
                </div>
                <div class="tick-track">
                  {['起点', interval + ' 分钟', 2 * interval + ' 分钟', 3 * interval + ' 分钟'].map(
                    (t, n) => (
                      <span key={n}>
                        <i />
                        {t}
                      </span>
                    )
                  )}
                </div>
              </div>
            )}
            <button class="link f13" onClick={() => a.go('runtime', { tab: '巡检与对账' })}>
              巡检与对账
              <I n="arrow" size={14} />
            </button>
          </section>
        )}
        <FocusPanel key={section} {...{ a, p: current, kit, f: field }} />
      </div>
    </div>
  )
}
export function Follow({ a, p, kit }) {
  const [key, choose] = usePageValue(a, 'follow-field', a.opts.highlight || 'follow.mode')
  const items = kit.configItems.filter((f) => f.tab === '群跟进'),
    cfg = p.config.effective.follow
  return (
    <div class="stack g12">
      <div class="between wrap">
        <h2>跟进时段</h2>
        <small>{p.isBase ? '我的默认设置' : uniqueRepo(a.data, p.id)}</small>
      </div>
      <div class="decision-grid">
        <section class="box schedule-lines">
          <div class="follow-calendar">
            <div class="between">
              <b>{cfg?.work_hours || '时段未核实'}</b>
              <small>{cfg?.workdays_only ? '仅工作日' : '含周末'}</small>
            </div>
            <div>
              {Array.from('一二三四五六日').map((d, n) => (
                <span key={d} class={n > 4 && cfg?.workdays_only ? 'off' : ''}>
                  {d}
                </span>
              ))}
            </div>
          </div>
          {items.map((f) => (
            <button
              key={f.key}
              class="cadence-row"
              aria-pressed={key === f.key}
              onClick={() => choose(f.key)}
            >
              <span class="pace-icon">
                <I n={f.kind === 'bool' ? 'calendar' : f.kind === 'texts' ? 'note' : 'clock'} />
              </span>
              <span>
                <b>{f.label}</b>
              </span>
              <strong>{kit.display(p, f)}</strong>
              <I n="right" size={14} />
            </button>
          ))}
          <button class="link f13" onClick={() => a.go('tools', { category: '群跟进' })}>
            查看跟进与回复预检
            <I n="arrow" size={14} />
          </button>
        </section>
        <FocusPanel {...{ a, p, kit, f: items.find((f) => f.key === key) || items[0] }} />
      </div>
    </div>
  )
}

import { BodySearch, searchable } from './documents.jsx'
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
  Note,
  Empty,
  Pill,
  useState,
  usePageValue,
  TabStrip,
  useRef,
  useEffect,
} from './ui.jsx'
import {
  short,
  uniqueRepo,
  bucket,
  buckets,
  tones,
  completed,
  active,
  inInbox,
  mainConflict,
  isFollow,
  attention,
  unitName,
  observationGap,
  tag,
  action,
  findIssue,
  emptyPool,
  titleFor,
  valueAt,
} from '../prototype/model.js'

import { DesignShelf } from './catalog.jsx'
import { changesIn } from './brief.js'
import {
  backlog,
  inCategory,
  statusFilter,
  categoryOptions,
  matchesRequirement,
  outcomes,
  outcomeName,
  forOutcome,
} from './catalog.js'
import { waterRows } from './retrospective.js'
import { ModelShortcut, NoDecisions, ProjectHub, HistoryLinks } from './overview.jsx'
import { Portfolio } from './portfolio.jsx'
import { preferenceSummary } from '../prototype/preferences.js'
import { machineLimit, limitText } from './capacity.js'

export function State({ i }) {
  const [text, tone, icon] = tag(i)
  return (
    <Pill tone={tone} icon={icon}>
      {text}
    </Pill>
  )
}
export function Track({ i }) {
  const total = i.stages?.length,
    n = completed(i)
  if (i.draft) return <span class="small">—</span>
  if (!total) return <span class="small">{i.plan ? '阶段未提供' : '未设路线'}</span>
  return (
    <span
      class="route"
      role="img"
      title={'已完成 ' + n + ' / ' + total + ' 个阶段'}
      aria-label={'已完成 ' + n + ' / ' + total + ' 个阶段'}
    >
      <span class="pieces">
        {i.stages.map((s, k) => (
          <span key={k} class={s.done ? 'done' : s.current ? 'now' : ''} />
        ))}
      </span>
      <span class="fraction">
        {n}
        <span> / </span>
        {total}
      </span>
    </span>
  )
}
export function TaskLine({ i, a, expanded = false }) {
  const [label, tone, symbol, why] = action(i)
  return (
    <button class="taskLine" onClick={() => a.open(i, 'deal')}>
      <span class={'task-icon ' + tone}>
        <I n={symbol} size={17} />
      </span>
      <span class="grow">
        <span class="task-title clip" title={i.title}>
          {i.title}
        </span>
        <span class="task-meta clip" title={why}>
          {titleFor(i)}
          {expanded
            ? unitName(i)
              ? '  ·  ' + unitName(i)
              : ''
            : '　' +
              (i.blocked
                ? i.blockers?.[0]?.kind === 'review_limit_locked'
                  ? '审稿已达上限'
                  : why
                : symbol === 'merge'
                ? '等待主干合入决定'
                : i.demoHint || why)}
        </span>
        {expanded && <span class="explain">{why}</span>}
      </span>
      <span class={'task-action ' + tone}>
        {label}
        <I n="right" size={14} />
      </span>
    </button>
  )
}
export function Donut({ list, onChoose, partial, selected }) {
  const [peek, setPeek] = useState(''),
    total = list.length
  const cats = ['active', 'planned', 'queue', 'paused', 'external']
    .map((key) => ({ key, n: list.filter((i) => bucket(i) === key).length }))
    .filter((c) => c.key !== 'external' || c.n)
  const count = cats.filter((c) => c.n).length
  let start = 0
  return (
    <div class="distribution">
      <div class="donut" onMouseLeave={() => setPeek('')}>
        <svg aria-hidden="true" viewBox="0 0 140 140">
          {!total && <circle cx="70" cy="70" r="58" fill="none" stroke="var(--fog)" stroke-width="15" />}
          {cats.map(({ key, n }) => {
            if (!n) return null
            const len = (n / total) * 360,
              gap = count > 1 ? Math.min(len * 0.25, 3.4) : 0,
              at = start
            start += len
            return (
              <circle
                key={key}
                cx="70"
                cy="70"
                r="58"
                pathLength="360"
                fill="none"
                stroke={'var(--slice-' + key + ')'}
                stroke-width={peek === key ? 18 : 15}
                stroke-dasharray={len - gap + ' ' + (360 - len + gap)}
                transform={'rotate(' + (at - 90 + gap / 2) + ' 70 70)'}
                opacity={peek && peek !== key ? 0.48 : 1}
                onMouseEnter={() => setPeek(key)}
                onClick={() => onChoose(key)}
              />
            )
          })}
        </svg>
        <button
          class="donut-label"
          onMouseEnter={() => setPeek('')}
          onFocus={() => setPeek('')}
          onClick={() => onChoose('all')}
          title="查看未结束需求"
        >
          <b>{peek ? cats.find((c) => c.key === peek)?.n : total}</b>
          <small>{peek ? buckets[peek] : '未结束'}</small>
        </button>
      </div>
      <div class="legend">
        {cats.map(({ key, n }) => (
          <button
            key={key}
            aria-pressed={selected != null ? selected === key : undefined}
            class={peek === key ? 'over' : ''}
            onClick={() => onChoose(key)}
            onMouseEnter={() => setPeek(key)}
            onMouseLeave={() => setPeek('')}
            onFocus={() => setPeek(key)}
            onBlur={() => setPeek('')}
          >
            <i style={{ background: 'var(--slice-' + key + ')' }} />
            <span>{buckets[key]}</span>
            <b>{n}</b>
            <I n="right" size={13} />
          </button>
        ))}
      </div>
    </div>
  )
}
const labelStage = (i) => unitName(i) || (i.plan?.tier ? i.plan.tier + '路线' : '—')
const shortStage = (i) => {
  const label = labelStage(i)
  if (label.length <= 11) return label
  const unit = i.current_unit || i.stages?.find((s) => s.current)
  if (!unit?.id) return '—'
  const kind = i.current_unit ? unit.kind : 'stage'
  return ({ stage: '阶段 ', ruling: '裁决 ', retro: '复盘 ', fix_batch: '修复 ' }[kind] || '') + unit.id
}
export function IssueTable({ items, a, label = '需求清单', empty = '暂无对应需求', desc, reset }) {
  if (!items.length)
    return (
      <Empty title={empty} desc={desc}>
        {reset && <Button onClick={reset}>清除筛选</Button>}
      </Empty>
    )
  return (
    <div class="issue-table" role="group" aria-label={label} onKeyDown={(e) => moveRow(e, '.issue-line')}>
      <div class="issue-head issue-cols" aria-hidden="true">
        <span>需求</span>
        <span class="repo-col">所属工程</span>
        <span class="stage-col">当前阶段</span>
        <span class="route-col">已完成阶段</span>
        <span>状态</span>
        <span />
      </div>
      {items.map((i) => (
        <button key={i.issue} class="issue-cols issue-line" onClick={() => a.open(i)}>
          <span class={'issue-name ' + (unitName(i)?.length > 11 ? 'long-name' : '')}>
            <span class="issue-title clip" title={i.title}>
              {i.title}
            </span>
            {unitName(i)?.length > 11 && (
              <span class="long-task clip" title={unitName(i)}>
                {unitName(i)}
              </span>
            )}
            <span class="mobile-meta clip" title={i.repo}>
              {short(i.repo)}
              {shortStage(i) !== '—' ? ' · ' + shortStage(i) : ''}
            </span>
            <span class="number">{i.draft ? '草稿' : '#' + i.number}</span>
          </span>
          <span class="repo-col flex g8">
            <ProjectMark id={i.repo} size={22} />
            <span class="clip" title={i.repo}>
              {short(i.repo)}
            </span>
          </span>
          <span class="stage-col clip" title={labelStage(i)}>
            {shortStage(i)}
          </span>
          <span class="route-col">
            <Track i={i} />
          </span>
          <State i={i} />
          <I n="right" size={15} cl="row-chev" />
        </button>
      ))}
    </div>
  )
}
function FocusPanel({ i, a, partial }) {
  const needs = attention(i),
    gap = observationGap(i),
    activeUnit = unitName(i)
  return (
    <section class="box overview-panel focus-panel">
      <div class="section-top">
        <h2>
          {needs ? '待我处理' : '当前需求'}
          {needs && <span class="count">1</span>}
        </h2>
        <button class="quiet" onClick={() => a.go('inbox')}>
          {needs ? '查看待办' : partial ? '已查范围待办 0' : '待我处理 0'}
          <I n="arrow" size={15} />
        </button>
      </div>
      <button class="spotlight" onClick={() => a.open(i, needs ? 'deal' : 'summary')}>
        <div class="between">
          <span class="line f13 sub">
            <ProjectMark id={i.repo} size={21} />
            {titleFor(i)}
          </span>
          <State i={i} />
        </div>
        <b>{i.title}</b>
        {needs ? (
          <span class="focus-stage">
            {(mainConflict(i) || i.unanswered_asks?.[0])?.summary || action(i)[3]}
          </span>
        ) : (
          activeUnit && (
            <span class="focus-stage">
              {i.current_unit?.id && (
                <strong>
                  {i.current_unit.kind === 'stage' ? '阶段 ' : ''}
                  {i.current_unit.id}
                </strong>
              )}
              {activeUnit}
            </span>
          )
        )}
        <span class="between wrap">
          <Track i={i} />
          <span class={'line small ' + (needs ? 'focus-link' : '')}>
            {needs
              ? action(i)[0]
              : gap
              ? { unknown: '无法确认会话是否运行', missing: '本次未找到会话', exited: '会话已退出，待核对' }[
                  gap
                ]
              : '查看详情'}
            <I n="right" size={14} />
          </span>
        </span>
      </button>
    </section>
  )
}
function QuietDay({ a, history, partial }) {
  const results = ['完成', '暂停', '放弃']
    .map((key) => [key, history.filter((i) => i.closed?.result === key).length])
    .filter((x) => x[1] > 0)
  return (
    <div class="overview-grid">
      <section class="box overview-panel rest-message">
        <div class="rest-body">
          <span class={'rest-done' + (partial ? ' uncertain' : '')}>
            <I n={partial ? 'cloud' : 'ok'} size={partial ? 23 : 26} />
          </span>
          <h3>{partial ? '已查范围内暂无在办需求' : '暂无在办需求'}</h3>
        </div>
      </section>
      {history.length ? (
        <section class="box overview-panel rest-results">
          <div class="section-top">
            <h2>
              已结束需求 <span class="count">{history.length}</span>
            </h2>
            <button class="quiet" onClick={() => a.go('retro')}>
              查看复盘
              <I n="arrow" size={15} />
            </button>
          </div>
          <div class="rest-track" aria-hidden="true">
            {results.map(([key, n], k) => (
              <span class={'r' + ['完成', '暂停', '放弃'].indexOf(key)} style={{ flex: n }} />
            ))}
          </div>
          <div class="rest-counts">
            {results.map(([key, n]) => (
              <button key={key} onClick={() => a.go('retro', { tab: '交付记录', result: key })}>
                <i class={'r' + ['完成', '暂停', '放弃'].indexOf(key)} />
                <span>{key === '暂停' ? '暂停收尾' : key}</span>
                <b>{n}</b>
                <I n="right" size={14} />
              </button>
            ))}
          </div>
        </section>
      ) : (
        <section class="box overview-panel">
          <div class="section-top">
            <h2>工程与记录</h2>
          </div>
          <div class="rest-shortcuts">
            {[
              ['tune', '检查生效偏好', '对照每个工程的配置和来源', () => a.config('总览')],
              [
                'chart',
                a.data.status.filter.include_ended ? '查看复盘' : '本次未读取历史',
                a.data.status.filter.include_ended ? '查看复盘便签与增量' : '查看如何采集已结束需求',
                () => (a.data.status.filter.include_ended ? a.go('retro') : a.modal('data')),
              ],
              ['folder', '接入新工程', '预览仓库、主检出与工程组', () => a.modal('onboard')],
            ].map(([n, t, d, fn]) => (
              <button onClick={fn}>
                <I n={n} />
                <span class="grow">
                  <b>{t}</b>
                  <small>{d}</small>
                </span>
                <I n="right" size={15} />
              </button>
            ))}
          </div>
        </section>
      )}
    </div>
  )
}
export function Overview({ a }) {
  const { todo, live, repos, offline, missing, sessions } = a.view,
    [filter, set] = usePageValue(a, 'filter', () =>
      live.some(active)
        ? 'active'
        : live.some((i) => ['planned', 'queue'].includes(bucket(i)))
        ? 'backlog'
        : 'active'
    )
  const activeList = live.filter(active),
    rest = live.filter((i) => ['planned', 'queue'].includes(bucket(i)))
  const rows = filter === 'active' ? activeList : rest
  const byRepo = filter === 'portfolio'
  const goBucket = (k) => a.go('issues', { filter: k })
  const key = 'patrol.interval_minutes',
    ivs = [...new Set(repos.map((p) => valueAt(p.config?.effective, key)))],
    origins = new Set(repos.map((p) => p.config?.sources?.[key])),
    compareInterval =
      repos.length > 1 &&
      (ivs.length > 1 || origins.size > 1 || origins.has('未核实') || origins.has(undefined)),
    interval = ivs.length === 1 && ivs[0] != null ? ivs[0] + ' 分钟' : ivs.length > 1 ? '按工程' : '未提供'
  const limit = machineLimit(a.data, 'max_mainline_sessions'),
    cnt = sessions.filter((s) => s.host_state === 'running' && s.git_state === 'running').length
  const partial = offline.length + missing.length + a.view.uncovered.length > 0
  const noRead =
    !a.view.issues.length && new Set([...offline, ...missing, ...a.view.uncovered]).size === repos.length
  const history = a.view.issues.filter((i) => bucket(i) === 'ended')
  if (noRead)
    return (
      <div class="stack">
        <Empty icon="cloud" title="当前范围没有可用的需求数据">
          <Button onClick={() => a.config('工程与轨道')}>查看工程配置</Button>
        </Empty>
        <Projects a={a} shortList />
      </div>
    )
  return (
    <>
      {!live.length ? (
        <QuietDay a={a} partial={partial} history={history} />
      ) : (
        <div class="overview-grid">
          <section class="box overview-panel">
            <div class="section-top distribution-title">
              {a.data.status.filter.include_ended ? (
                <div class="distribution-switch">
                  <h2>
                    <button title="查看当前范围的全部需求" onClick={() => goBucket('total')}>
                      {partial ? '已查到' : '全部需求'} <b>{a.view.issues.length}</b>
                    </button>
                  </h2>
                  <button class="history-jump" onClick={() => goBucket('ended')}>
                    已结束 {history.length}
                  </button>
                </div>
              ) : (
                <h2>在办需求</h2>
              )}
              {!partial && (
                <button class="quiet" onClick={() => a.go('repos')}>
                  {repos.length} 个工程
                  <I n="right" size={14} />
                </button>
              )}
            </div>
            <Donut list={live} onChoose={goBucket} partial={partial} />
          </section>
          {live.length === 1 || todo.length === 1 ? (
            <FocusPanel a={a} i={todo[0] || live[0]} partial={partial} />
          ) : !todo.length ? (
            <NoDecisions a={a} partial={partial} />
          ) : (
            <section class="box overview-panel attention">
              <div class="section-top">
                <h2>
                  待我处理{' '}
                  <span title="已计入需求总数，一条需求只算一次" class="count">
                    {todo.length}
                  </span>
                </h2>
                <button class="quiet" onClick={() => a.go('inbox')}>
                  全部查看
                  <I n="arrow" size={15} />
                </button>
              </div>
              <div class="tasks">
                {todo.slice(0, 3).map((i) => (
                  <TaskLine key={i.issue} i={i} a={a} />
                ))}
              </div>
            </section>
          )}
        </div>
      )}
      <div class="runtime">
        <button onClick={() => a.go('runtime')} title="查看 Loop 记录及实际运行状态">
          <span class={'pulse' + (cnt === 0 ? ' quiet-pulse' : '')}>
            <I n="run" size={18} />
          </span>
          {partial ? '已查到会话' : sessions.length !== cnt || !cnt ? '当前会话' : '运行中会话'}{' '}
          <strong>{sessions.length}</strong>
          {sessions.length !== cnt ? (
            <small>
              {!cnt && sessions.every((s) => s.host_state === 'unknown')
                ? '状态未知'
                : !cnt && sessions.every((s) => s.host_state === 'missing')
                ? '未找到'
                : '确认运行 ' + cnt}
            </small>
          ) : partial && cnt ? (
            <small>运行中 {cnt}</small>
          ) : (
            sessions.some(isFollow) && <small>含跟进 {sessions.filter(isFollow).length}</small>
          )}
        </button>
        <i />
        <button
          onClick={() =>
            a.go('settings', { tab: '并发与巡检', highlight: 'concurrency.max_mainline_sessions' })
          }
        >
          全机主线上限 <strong>{limitText(limit)}</strong>
        </button>
        <i />
        <button
          title={compareInterval ? '对比各工程巡检间隔与来源' : '查看巡检间隔与来源'}
          onClick={() =>
            a.go(
              'settings',
              compareInterval ? { tab: '总览', compare: key } : { tab: '并发与巡检', highlight: key }
            )
          }
        >
          巡检间隔 <strong>{interval}</strong>
          {!compareInterval && repos[0]?.config?.sources?.[key] && (
            <small>· {repos[0].config.sources[key]}</small>
          )}
          {compareInterval && ivs.length === 1 && ivs[0] != null && <small>· 来源不一</small>}
        </button>
        <ModelShortcut a={a} />
        <button class="runtime-link" onClick={() => a.config('总览')}>
          配置与来源 <I n="right" size={14} />
        </button>
      </div>
      {live.length > 1 && (activeList.length || rest.length) ? (
        <section class="progress-block">
          <div class="section-top">
            <div class="flex g12">
              <h2>需求进展</h2>
              <Segments
                values={[
                  ['active', '推进中 ' + activeList.length],
                  ['backlog', '未开工 ' + rest.length],
                  ...(repos.length > 1 ? [['portfolio', '按工程']] : []),
                ]}
                value={filter}
                onChange={set}
                label="需求进展"
              />
            </div>
            <button
              class="quiet"
              onClick={() => (byRepo ? a.go('repos', { panel: 'work' }) : goBucket('all'))}
            >
              {byRepo ? '管理工程' : '需求池'}
              <I n="arrow" size={15} />
            </button>
          </div>
          {byRepo ? (
            <Portfolio a={a} />
          ) : (
            <>
              <IssueTable
                items={rows.slice(0, 8)}
                a={a}
                empty={
                  partial
                    ? '已查工程内暂无此类需求'
                    : '当前没有' + (filter === 'active' ? '推进中' : '未开工') + '的需求'
                }
              />
              {rows.length > 8 && (
                <button class="more-list" onClick={() => goBucket(filter)}>
                  查看全部 {rows.length} 条<I n="arrow" size={15} />
                </button>
              )}
            </>
          )}
        </section>
      ) : null}
      {!byRepo && (live.length <= 1 || rows.length < 4) && <Projects a={a} shortList />}
      {live.length <= 1 || todo.length || (a.data.changes && changesIn(a)?.size) ? (
        <HistoryLinks a={a} />
      ) : null}
    </>
  )
}
export function Projects({ a, shortList = false }) {
  if (!shortList) return <ProjectHub a={a} portfolio={<Portfolio a={a} />} />
  const { repos, live, offline, missing } = a.view
  const pending = new Map(waterRows(a.data, repos).map((row) => [row.repo.id, row]))
  const history = !!a.data.status.filter?.include_ended
  const showCurrent =
    !!live.length || !history || !!(offline.length + missing.length + a.view.uncovered.length)
  const skipLabel = (id) =>
    offline.includes(id)
      ? '离线跳过'
      : a.view.uncovered.includes(id)
      ? '未配置账号'
      : missing.includes(id)
      ? '未查全'
      : ''
  return (
    <section class="projects mt">
      <div class="section-top">
        <h2>
          维护中的工程 <span class="count">{repos.length}</span>
        </h2>
        <button class="quiet" onClick={() => a.go('repos')}>
          管理工程
          <I n="arrow" size={15} />
        </button>
      </div>
      {live.length > 1 ? (
        <Portfolio a={a} />
      ) : (
        <div class="box rows" onKeyDown={(e) => moveRow(e, '.project-name')}>
          {repos.map((p) => {
            const pref = preferenceSummary(p)
            const name = uniqueRepo(a.data, p.id)
            const gap = skipLabel(p.id)
            const list = live.filter((i) => i.repo === p.id)
            const archived = a.view.issues.filter((i) => i.repo === p.id && bucket(i) === 'ended').length
            const water = pending.get(p.id)
            const activeStatus = !list.length
              ? '在办'
              : { paused: '已暂停', external: '待对账', planned: '已规划', queue: '待规划' }[
                  bucket(list[0])
                ] || '推进中'
            const metric = (label, value, action, reason = '') => {
              const text = (
                <>
                  {label} <b>{value ?? '—'}</b>
                </>
              )
              return value > 0 ? (
                <button aria-label={name + ' ' + label + ' ' + value} onClick={action}>
                  {text}
                  <I n="right" size={13} />
                </button>
              ) : (
                <span title={reason || undefined} aria-label={name + ' ' + label + ' ' + (reason || '0')}>
                  {text}
                </span>
              )
            }
            return (
              <div key={p.id} class="project-line ruleRow">
                <button class="project-name" onClick={() => a.choose('r:' + p.id, 'home')}>
                  <ProjectMark id={p.id} size={32} />
                  <span class="grow">
                    <b class="clip" title={p.id}>
                      {uniqueRepo(a.data, p.id)}
                    </b>
                    <small class="clip">
                      {p.forge === 'github' ? 'GitHub' : p.forge === 'gitlab' ? 'GitLab' : '自动选择'} ·{' '}
                      {p.groups.join('、') || '未分组'}
                    </small>
                  </span>
                </button>
                <div class="project-meta">
                  <div class="project-stats">
                    {showCurrent &&
                      (gap && !list.length ? (
                        <button onClick={() => a.modal('data')} aria-label={name + ' ' + gap + '，查看范围'}>
                          <Pill
                            tone={gap === '离线跳过' ? 'muted' : 'amber'}
                            icon={gap === '离线跳过' ? 'cloud' : 'info'}
                          >
                            {gap}
                          </Pill>
                        </button>
                      ) : (
                        metric(activeStatus, list.length, () =>
                          a.choose('r:' + p.id, 'issues', { filter: bucket(list[0]) })
                        )
                      ))}
                    {history &&
                      metric(
                        '已结束',
                        gap && !archived ? null : archived,
                        () => a.choose('r:' + p.id, 'retro', { tab: '交付记录' }),
                        gap
                      )}
                    {history &&
                      metric(
                        '待盘点',
                        water?.quantity,
                        () => a.choose('r:' + p.id, 'retro', { tab: '待盘点', water: p.id }),
                        water?.reason
                      )}
                  </div>
                  <button
                    class={
                      'project-pref source ' +
                      ({ 工程: 'violet', 个人: 'blue', 内置: 'muted' }[pref.layer] || 'amber')
                    }
                    aria-label={name + ' ' + pref.label + '，查看偏好来源'}
                    title={name + ' · 查看偏好文件和来源'}
                    onClick={() =>
                      a.go('settings', { repo: p.id, tab: '文件与覆盖', expandFile: pref.layer })
                    }
                  >
                    <i />
                    {pref.label}
                    <I n="right" size={13} />
                  </button>
                </div>
                <Button
                  cl="ghost"
                  icon="tune"
                  aria-label={name + ' 仓库配置'}
                  onClick={() => a.config('工程与轨道', p.id)}
                >
                  配置
                </Button>
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}
export function Pool({ a }) {
  const [q, search] = usePageValue(a, 'q', ''),
    [mode, setMode] = usePageValue(a, 'mode', a.opts.mode || 'list'),
    [tier, chooseTier] = usePageValue(a, 'tier', ''),
    [sort, setSort] = usePageValue(a, 'sort', '')
  const history = !!a.data.status.filter?.include_ended
  const [outcome, changeOutcome] = usePageValue(a, 'outcome', '全部')
  const filter =
    a.opts.filter === 'total' && !history
      ? 'all'
      : a.opts.filter || (!a.view.live.length && a.view.issues.length && history ? 'ended' : 'all')
  const drafts = a.drafts.filter((i) => a.view.repos.some((r) => r.id === i.repo))
  const all = [...drafts, ...a.view.issues]
  const searching = !a.demo && mode === 'read' && filter !== 'draft' && searchable(q)
  const filtered = all.filter((i) => matchesRequirement(i, q, tier, mode === 'read'))
  const entries = categoryOptions(all, filter, history)
  const inView = filtered.filter((i) => inCategory(i, filter))
  const rows = filter === 'ended' ? inView.filter((i) => forOutcome(i, outcome)) : inView
  const top = statusFilter(filter)
  const choose = (k) => {
    changeOutcome('全部')
    a.options({ filter: k })
  }
  const elsewhere =
    q.trim() && filter !== 'total' && filter !== 'draft'
      ? filtered.filter((i) => !i.draft && !rows.includes(i)).length
      : 0
  const expand = () => choose(history ? 'total' : 'all')
  if (sort)
    rows.sort((x, y) =>
      sort === 'repo'
        ? x.repo.localeCompare(y.repo)
        : sort === 'stage'
        ? completed(y) - completed(x)
        : x.title.localeCompare(y.title, 'zh-CN')
    )
  const reset = () => {
    chooseTier('')
    changeOutcome('全部')
    search('')
    bar.current.querySelector('input')?.focus()
  }
  const empty = emptyPool(a.view, filter, a.data.status.filter?.include_ended)
  const showMore = () => {
    if (empty.target === 'history') return a.modal('data')
    if (empty.target === 'new') return a.modal('new')
    choose(empty.target)
    bar.current.querySelector('input')?.focus()
  }
  const hist = filter === 'ended' && !a.data.status.filter?.include_ended
  const unread =
    !a.view.issues.length &&
    a.view.repos.every((p) => [...a.view.offline, ...a.view.missing, ...a.view.uncovered].includes(p.id))
  const bar = useRef(null)
  useEffect(() => {
    if (a.opts.savedDraft && !a.returning) {
      search('')
      chooseTier('')
      setSort('')
    }
  }, [a.opts])
  useEffect(() => {
    const head = bar.current
    const sync = () => head.parentElement.style.setProperty('--pool-head', head.offsetHeight + 'px')
    const obs = new ResizeObserver(sync)
    sync()
    obs.observe(head)
    return () => obs.disconnect()
  }, [])
  useEffect(() => {
    if (!a.returning) bar.current?.closest('main')?.scrollTo({ top: 0 })
  }, [filter, q, tier, mode, sort, outcome])
  return (
    <section class={'stack pool' + (mode === 'read' ? ' reading-mode' : '')}>
      <div ref={bar} class="pool-controls">
        <TabStrip cl="filters" label="需求分类">
          {entries.map(([k, t]) => (
            <button key={k} aria-pressed={top === k} onClick={() => choose(k)}>
              {t}
              <span>
                {(k === 'ended' && !a.data.status.filter?.include_ended) || (unread && k !== 'draft')
                  ? '–'
                  : filtered.filter((i) => inCategory(i, k)).length}
              </span>
            </button>
          ))}
        </TabStrip>
        <div class="listTools wrap">
          <label class="inputWithI">
            <I n="search" />
            <input
              value={q}
              onInput={(e) => search(e.currentTarget.value)}
              type="search"
              aria-label="筛选需求"
              placeholder={mode === 'read' ? '搜索标题、编号或原文' : '搜索标题、工程或编号'}
            />
          </label>
          <ButtonSelect
            icon="filter"
            label="档位"
            value={tier}
            onChange={chooseTier}
            options={[['', '全部档位'], ...['直行', '定型', '实证'].map((t) => [t, t])]}
          />
          <ButtonSelect
            icon="sort"
            label="排序"
            value={sort}
            onChange={setSort}
            options={[
              ['', '默认排序'],
              ['repo', '按工程'],
              ['stage', '已完成阶段数'],
              ['name', '按标题'],
            ]}
          />
          <Segments
            value={mode}
            showNames
            onChange={setMode}
            values={[
              ['list', '列表', 'list'],
              ['board', '看板', 'board'],
              ['read', '连读设计', 'book'],
            ]}
            cl="end modes"
          />
        </div>
        {searching && <BodySearch key={q} reader={a.reader} view={a.view} term={q} />}
        {top === 'backlog' && (
          <div class="between wrap sub-status">
            <Segments
              label="未开工分类"
              value={filter}
              onChange={choose}
              values={[
                ['backlog', '全部'],
                ['planned', '已规划'],
                ['queue', '待规划'],
              ].map(([k, label]) => [k, label + ' ' + filtered.filter((i) => inCategory(i, k)).length])}
            />
          </div>
        )}
        {top === 'ended' && history && (
          <div class="between wrap sub-status">
            <Segments
              label="收尾分类"
              value={outcome}
              onChange={changeOutcome}
              values={outcomes.map((k) => [
                k,
                outcomeName(k) + ' ' + inView.filter((i) => forOutcome(i, k)).length,
              ])}
            />
            <button class="quiet" onClick={() => a.go('retro', { tab: '交付记录', result: outcome })}>
              交付与复盘
              <I n="arrow" size={14} />
            </button>
          </div>
        )}
        {!!elsewhere && (
          <div class="wrap between pool-outside">
            <button class="link f13" onClick={expand}>
              其他分类还有 {elsewhere} 条匹配，查看全部
              <I n="arrow" size={14} />
            </button>
          </div>
        )}
      </div>
      {unread && filter !== 'draft' ? (
        <Empty icon="cloud" title="当前范围没有可核实的需求">
          <Button onClick={() => a.modal('data')}>核对范围</Button>
        </Empty>
      ) : hist ? (
        <Empty title="未采集历史需求">
          <Button onClick={() => a.modal('data')}>如何采集</Button>
        </Empty>
      ) : !rows.length && filter === 'ended' && outcome !== '全部' ? (
        <Empty title="没有符合此收尾结果的需求">
          <Button onClick={() => changeOutcome('全部')}>查看全部收尾结果</Button>
        </Empty>
      ) : !rows.length && !q && !tier ? (
        <Empty icon={filter === 'ended' ? 'clock' : 'stack'} title={empty.title}>
          <Button onClick={showMore}>{empty.label}</Button>
        </Empty>
      ) : mode === 'read' && rows.length ? (
        <DesignShelf {...{ a, rows, q }} />
      ) : mode === 'list' || !rows.length ? (
        <IssueTable items={rows} a={a} reset={q || tier ? reset : null} empty={searching ? '已检索范围内暂无匹配' : '没有匹配的需求'} />
      ) : (
        <div class="kanban" onKeyDown={(e) => moveRow(e, '.kanban-card')}>
          {Object.entries(buckets)
            .filter(([k]) => rows.some((i) => bucket(i) === k))
            .map(([k, t]) => (
              <div class="lane" key={k}>
                <h3>
                  {t} <span class="count">{rows.filter((i) => bucket(i) === k).length}</span>
                </h3>
                {rows
                  .filter((i) => bucket(i) === k)
                  .map((i) => (
                    <button class="box kanban-card" key={i.issue} onClick={() => a.open(i)}>
                      <small class="line">
                        <ProjectMark id={i.repo} size={19} />
                        {titleFor(i)}
                      </small>
                      <b>{i.title}</b>
                      {(unitName(i) ||
                        i.plan?.tier ||
                        attention(i) ||
                        ['active', 'ended'].includes(bucket(i))) && (
                        <div class="between wrap">
                          <small>{unitName(i) || (i.plan?.tier && i.plan.tier + '路线')}</small>
                          {(attention(i) || ['active', 'ended'].includes(bucket(i))) && <State i={i} />}
                        </div>
                      )}
                    </button>
                  ))}
              </div>
            ))}
        </div>
      )}
      {top === 'draft' && drafts.length > 0 && <small>草稿仅在本窗口，不计入需求总数。</small>}
    </section>
  )
}

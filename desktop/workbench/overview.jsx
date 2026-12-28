import {
  h,
  Fragment,
  I,
  Button,
  IconButton,
  ProjectMark,
  TabStrip,
  Pill,
  Empty,
  usePageValue,
  moveRow,
} from './ui.jsx'
import { uniqueRepo, titleFor, bucket, displayPath } from '../prototype/model.js'
import { registryRows, deltaLine, groupRows } from './overview.js'
import { limitText } from './capacity.js'
import { changesIn } from './brief.js'
import { personalContext, modelParts } from './scope.js'
import { configItems } from './capabilities.js'
import { notesIn, reviewSummary, allIdeas, reportsIn, retroFiles } from './retrospective.js'
import { hasText } from './reading.js'

export function ModelShortcut({ a }) {
  const entry = personalContext(a.data).config?.models?.stage
  const model = entry?.candidates?.[0]?.model
  const suffix = model
    ? modelParts(model).name
    : entry?.count
    ? entry.count + ' 个候选'
    : entry?.count === 0
    ? '未指定'
    : '待核实'
  return (
    <>
      <i class="runtime-model-div" />
      <button
        class="runtime-model"
        title={'通用阶段 · ' + (model || suffix) + '。查看各角色的独立设置'}
        aria-label={'通用阶段首选模型 ' + (model || suffix) + '，查看角色模型'}
        onClick={() => a.go('settings', { tab: '角色模型', highlight: 'models.stage' })}
      >
        <I n="cpu" size={15} />
        <span>通用阶段</span>
        <strong class="clip">{suffix}</strong>
      </button>
    </>
  )
}

function summaryItems(a) {
  const review = reviewSummary(a.data, a.view.repos),
    notes = notesIn(a),
    ideas = allIdeas(a)
  const reports = reportsIn(a)
  const compact = (n, unknown) => (unknown ? '—' : String(n))
  return [
    {
      icon: 'chart',
      name: '待盘点',
      count: review.total ?? '—',
      tab: '待盘点',
      tip:
        review.total == null
          ? '历史或水位缺失'
          : review.affected + ' 个工程有增量' + (review.missing ? ' · ' + review.missing + ' 个未计入' : ''),
    },
    {
      icon: 'chat',
      name: '摩擦记录',
      count: compact(notes.scoped.length, !notes.available && !notes.scoped.length),
      tip: notes.available
        ? a.scope === '*'
          ? '含 ' + notes.unbound + ' 条未绑定的记录'
          : '当前范围关联的便签'
        : '未采集本机便签',
    },
    {
      icon: 'review',
      name: '改进建议',
      count: compact(ideas.length, !ideas.length),
      tab: '改进跟踪',
      tip: ideas.length ? ideas.filter((i) => i.verified).length + ' 项已有验证记录' : '未找到报告中的建议',
    },
    {
      icon: 'file',
      name: '复盘报告',
      count: compact(reports.length, !reports.length && !retroFiles(a.data)?.reports),
      tab: '复盘报告',
      tip: reports.length ? '打开复盘报告' : retroFiles(a.data)?.reports ? '当前范围未找到报告' : '未采集报告',
    },
  ]
}
export function HistoryLinks({ a }) {
  return (
    <div class="history-links" role="group" aria-label="交付与复盘">
      {summaryItems(a).map(({ icon, name, count, tip, tab }) => (
        <button key={name} title={tip} onClick={() => a.go('retro', { tab: tab || name })}>
          <I n={icon} size={16} />
          <span>{name}</span>
          <b>{count}</b>
          <I n="right" size={14} />
        </button>
      ))}
    </div>
  )
}

export function NoDecisions({ a, partial }) {
  const delta = changesIn(a)
  const changes = delta?.issues?.slice(0, 3) || []
  const prefs = delta?.config?.slice(0, 3 - changes.length) || []
  const list = summaryItems(a)
  return (
    <section class="box overview-panel no-decisions">
      <div class="section-top">
        <h2>
          {delta?.size ? (
            <>
              <I n="clock" size={17} />
              上次以来<span class="count">{delta.size}</span>
            </>
          ) : (
            <>复盘与改进</>
          )}
        </h2>
        <button class="quiet" onClick={() => a.go('inbox')}>
          {partial ? '已查范围待办 0' : '待我处理 0'}
          <I n="arrow" size={15} />
        </button>
      </div>
      {delta?.size ? (
        <div class="delta-summary">
          {changes.map((row) => {
            const { path, status } = deltaLine(row),
              i = row.i
            return (
              <button
                class="update-line"
                key={i.issue}
                onClick={() => a.open(i)}
                title={i.title + ' · ' + path + ' · ' + status}
              >
                <ProjectMark id={i.repo} size={28} />
                <span class="grow">
                  <b class="clip">{i.title}</b>
                  <small class="clip">
                    {titleFor(i)}　{path}
                  </small>
                </span>
                <span class="clip">{status}</span>
                <I n="right" size={14} />
              </button>
            )
          })}
          {prefs.map(({ repo, key }) => {
            const f = configItems.find((item) => item.key === key)
            return (
              <button
                class="update-line"
                key={repo + key}
                title={key}
                onClick={() => a.go('settings', { tab: f?.tab || '文件与覆盖', highlight: f?.key, repo })}
              >
                <ProjectMark id={repo} size={28} />
                <span class="grow">
                  <b class="clip">{f?.label || key}</b>
                  <small class="clip">
                    {uniqueRepo(a.data, repo)}　{key}
                  </small>
                </span>
                <span class="clip">配置变化</span>
                <I n="right" size={14} />
              </button>
            )
          })}
          {delta.size > 3 && (
            <button class="change-range" onClick={() => a.modal('digest', { mode: 'diff' })}>
              全部变化
              <I n="right" size={14} />
            </button>
          )}
        </div>
      ) : (
        <div class="ideas-summary">
          {list.slice(0, 3).map(({ icon, name, count, tip, tab }) => (
            <button key={name} onClick={() => a.go('retro', { tab: tab || name })}>
              <I n={icon} size={16} />
              <b>{name}</b>
              <strong>{count}</strong>
              <small class="clip">{tip}</small>
              <I n="right" size={14} />
            </button>
          ))}
        </div>
      )}
    </section>
  )
}
const badge = (text, ok, icon) => (
  <span class={'binding' + (ok ? ' ok' : text === '待核实' || text === '离线跳过' ? ' muted' : ' alert')}>
    {!ok || text === '已就绪' ? <I n={ok ? 'ok' : icon || 'info'} size={15} /> : null}
    {text}
  </span>
)
function Setup({ a }) {
  const rows = registryRows(a.view)
  const [active, setActive] = usePageValue(a, 'setup-active', '')
  const [filter, setFilter] = usePageValue(a, 'setup-filter', a.opts.gaps ? 'gap' : 'all')
  const [q, change] = usePageValue(a, 'setup-q', '')
  const choices = [
    ['all', '已登记', () => true],
    ['bound', '已绑定', (r) => r.p.bound === true],
    ['ready', '初始化就绪', (r) => r.ready],
    ['gap', '需要核对', (r) => r.gap],
  ]
  const shown = rows
    .filter(choices.find(([k]) => k === filter)[2])
    .filter(({ p }) =>
      [p.id, p.path, p.path && displayPath(p.path, a)]
        .filter(Boolean)
        .some((term) => term.toLowerCase().includes(q.trim().toLowerCase()))
    )
  return (
    <div class="stack access-view">
      <div class="wrap between g12">
        <div class="wrap g8 setup-filters" role="group" aria-label="筛选接入状态">
          {choices.map(([key, label, test]) => (
            <button key={key} aria-pressed={filter === key} onClick={() => setFilter(key)}>
              {label}
              <b>{rows.filter(test).length}</b>
            </button>
          ))}
        </div>
        {rows.length > 5 && (
          <label class="inputWithI">
            <I n="search" size={15} />
            <input
              type="search"
              placeholder="工程名或本地路径"
              aria-label="查找登记工程"
              value={q}
              onInput={(e) => change(e.currentTarget.value)}
            />
          </label>
        )}
      </div>
      {shown.length ? (
        <div class="access-grid box" onKeyDown={(e) => moveRow(e, '.access-line')}>
          <div class="access-head access-grid-line" aria-hidden="true">
            <span>已登记工程</span>
            <span>主检出绑定</span>
            <span>初始化状态</span>
            <span>需求查询</span>
            <span />
          </div>
          {shown.map(({ p, access, bound, setup, issueCount, ready }) => {
            const name = uniqueRepo(a.data, p.id),
              expanded = active === p.id
            const source = p.forge === 'github' ? 'GitHub' : p.forge === 'gitlab' ? 'GitLab' : '自动选择'
            const help =
              p.setup === 'ready'
                ? '本机体检与仓库登记均已就绪。'
                : p.setup === 'machine_cold'
                ? '本机体检待完成。'
                : p.setup === 'repo_half_configured'
                ? '请核对登记的本地路径和当前仓库。'
                : p.setup === 'repo_unregistered'
                ? '当前路径未匹配到已登记的仓库。'
                : '未能核实登记目录，或本次未读取初始化信息。'
            return (
              <div key={p.id} class={'access-entry' + (expanded ? ' expanded' : '')}>
                <button
                  class="access-grid-line access-line"
                  aria-expanded={expanded}
                  onClick={() => setActive(expanded ? '' : p.id)}
                >
                  <span class="access-name">
                    <ProjectMark id={p.id} size={31} />
                    <span class="grow">
                      <b class="clip" title={p.id}>
                        {name}
                      </b>
                      <small class="clip">
                        {source} · {p.groups.join('、') || '未分组'}
                      </small>
                    </span>
                  </span>
                  <span>
                    <small>主检出</small>
                    {badge(bound, p.bound === true)}
                  </span>
                  <span>
                    <small>初始化</small>
                    {badge(setup, ready)}
                  </span>
                  <span>
                    <small>需求查询</small>
                    {badge(
                      access === '未覆盖' ? '未配置账号' : access,
                      access === '已查全',
                      access === '离线跳过' ? 'cloud' : 'info'
                    )}
                  </span>
                  <I n={expanded ? 'up' : 'down'} size={15} />
                </button>
                {expanded && (
                  <div class="access-detail stack g12">
                    <div class="access-data">
                      <span>登记标识</span>
                      <b>{p.id}</b>
                      {p.host && <>
                        <span>站点与负责人</span>
                        <div>{p.host} · {p.owner || '未配置账号'}</div>
                      </>}
                      {p.lastSuccess && <>
                        <span>上次查全</span>
                        <div>{new Date(p.lastSuccess.at).toLocaleString('zh-CN')} · 当时 {p.lastSuccess.count} 条，未计入本次</div>
                      </>}
                      <span>本地主检出</span>
                      <code>{p.path ? displayPath(p.path, a) : '本次未读取路径'}</code>
                      {(!ready || p.bound !== true) && (
                        <>
                          <span>接入判定</span>
                          <div>{help}</div>
                        </>
                      )}
                      <span>未结束需求</span>
                      <div>
                        {access === '已查全'
                          ? issueCount
                          : access === '离线跳过'
                          ? '离线跳过'
                          : access === '未覆盖'
                          ? '未配置账号'
                          : issueCount
                          ? '已查到 ' + issueCount
                          : access}
                      </div>
                    </div>
                    <div class="wrap g8">
                      <Button cl="outline" icon="home" onClick={() => a.choose('r:' + p.id, 'home', {})}>
                        工程工作台
                      </Button>
                      <Button cl="outline" icon="tune" onClick={() => a.config('工程与轨道', p.id)}>
                        接入设置
                      </Button>
                      <Button cl="ghost" icon="file" onClick={() => a.config('提示词', p.id)}>
                        {hasText(p.library?.team) ? '阅读团队提示' : '提示词 Hints'}
                      </Button>
                      {access !== '已查全' && (
                        <Button cl="ghost" icon="cloud" onClick={() => a.modal('data')}>
                          查看读取范围
                        </Button>
                      )}
                    </div>
                  </div>
                )}
              </div>
            )
          })}
        </div>
      ) : (
        <Empty
          icon={q ? 'search' : 'folder'}
          title={
            q ? '没有匹配的工程' : filter === 'gap' ? '当前工程都已就绪，需求已查全' : '没有符合条件的工程'
          }
        >
          <Button
            onClick={() => {
              setFilter('all')
              change('')
            }}
          >
            查看已登记工程
          </Button>
        </Empty>
      )}
    </div>
  )
}
export function ProjectHub({ a, portfolio }) {
  const [panel, setPanel] = usePageValue(a, 'project-panel', a.opts.panel || 'setup')
  const groups = panel === 'groups' ? groupRows(a.data, a.view) : []
  return (
    <section class="stack project-hub">
      <div class="wrap between g12">
        <TabStrip label="工程视图">
          {[
            ['setup', '绑定与初始化'],
            ['work', '需求分布'],
            ['groups', '工程组'],
          ].map(([v, t]) => (
            <button key={v} aria-pressed={panel === v} onClick={() => setPanel(v)}>
              {t}
            </button>
          ))}
        </TabStrip>
      </div>
      {panel === 'setup' ? (
        <Setup a={a} />
      ) : panel === 'work' ? (
        portfolio
      ) : groups.length ? (
        <div class="group-overview" onKeyDown={(e) => moveRow(e, '.group-link')}>
          <table aria-label="工程组的主仓需求与主线名额">
            <thead>
              <tr>
                <th scope="col">{a.scope.startsWith('r:') ? '所属工程组' : '工程组'}</th>
                <th scope="col">成员工程</th>
                <th scope="col">未结束需求</th>
                <th scope="col">其中待办</th>
                <th scope="col" title="参与主线占用的名额与单组上限">
                  主线占用 / 上限
                </th>
              </tr>
            </thead>
            <tbody>
              {groups.map((row) => {
                const { key, label, members, count, todo, partial, sessions, limit } = row
                const metric = (n, title, page, filter) =>
                  n ? (
                    <button
                      class={'team-metric' + (page === 'inbox' ? ' wait' : '')}
                      aria-label={label + ' ' + title + ' ' + n}
                      onClick={() => a.choose(key, page, { filter })}
                    >
                      {n}
                      <I n="right" size={13} />
                    </button>
                  ) : (
                    <span aria-label={n === null ? '未查全' : title + ' 0'}>{n ?? '—'}</span>
                  )
                return (
                  <tr key={key}>
                    <th scope="row">
                      <button
                        class="group-link"
                        aria-label={'打开工程组 ' + label}
                        onClick={() => a.choose(key, 'home', {})}
                      >
                        <I n="folder" />
                        <b>{label}</b>
                        <I n="right" size={14} />
                      </button>
                      {partial && <span class="team-gap">未查全</span>}
                    </th>
                    <td class="team-members">
                      <div>
                        {members.map((id) => (
                          <button key={id} title={id} onClick={() => a.choose('r:' + id, 'home', {})}>
                            <ProjectMark id={id} size={22} />
                            <span>{uniqueRepo(a.data, id)}</span>
                          </button>
                        ))}
                      </div>
                    </td>
                    <td data-label="未结束需求">{metric(count, '未结束需求', 'issues', 'all')}</td>
                    <td data-label="其中待办">{metric(todo, '待我处理', 'inbox', '全部')}</td>
                    <td data-label="主线占用 / 上限">
                      <button
                        class={'team-metric' + (limit > 0 && sessions >= limit ? ' limit' : '')}
                        aria-label={
                          label + ' 主线占用 ' + (sessions ?? '未查全') + ' 上限 ' + limitText(limit)
                        }
                        onClick={() =>
                          a.choose(key, 'runtime', { tab: '调度与排队', expand: true, quota: key })
                        }
                      >
                        {sessions ?? '—'} <span>/ {limitText(limit)}</span>
                        <I n="right" size={13} />
                      </button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <Empty icon="folder" title="当前范围没有工程组">
          <Button cl="outline" onClick={() => a.config('工程与轨道')}>
            查看接入设置
          </Button>
        </Empty>
      )}
    </section>
  )
}

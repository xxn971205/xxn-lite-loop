import { Results, useSave } from './save.jsx'
import { useTrial, trialRows } from './trial.js'
import { Process, Limits, Follow } from './decisions.jsx'
import { Library } from './library.jsx'
import { Roles, CandidateEditor } from './roles.jsx'
import {
  impactSummary,
  routeImpact,
  resolveRoute,
  builtIn,
  flowStops,
  personalContext,
  settingsContext,
  singleRepo,
  draftKey,
  roleSource,
  roleKey,
  stageOverrides,
  impactFor,
  namesFor,
  modelAfter,
} from './scope.js'
import {
  h,
  Fragment,
  I,
  IconButton,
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
  slots,
  valueAt,
  listOf,
  fileLayer,
  includes,
  displayPath,
  presets,
} from '../prototype/model.js'
import {
  sameValue,
  draftValue,
  layerValue,
  fileEntry,
  previewFiles,
  modelList,
  serial,
} from '../prototype/preferences.js'
import {
  commands,
  configItems,
  flow,
  models,
  limits,
  follow,
  infra,
  mainLimit,
  groupLimit,
  tabs,
} from './capabilities.js'
export { configItems }
const get = (p, f) =>
  f.prop
    ? p[f.prop]
    : f.kind === 'model'
    ? p.config.models[f.key.split('.')[1]]
    : valueAt(p.config.effective, f.key)
const source = (p, f) =>
  f.prop ? p.registrationSources?.[f.key] || '登记' : f.kind === 'model' ? get(p, f)?.source || '未核实' : p.config.sources[f.key] || '未核实'
const raw = (x, f) =>
  f.key === 'follow.mode'
    ? ({ native: '原生', external: '外部托管' }[x] || '未读取')
    : x === undefined
    ? '未提供'
    : f.key.startsWith('confirm.') && ['开', '关'].includes(x)
    ? x === '开'
      ? '需确认'
      : '免确认'
    : f.key.startsWith('gates.') && ['自动', '停'].includes(x)
    ? x === '停'
      ? '进入前停下'
      : '自动进入'
    : x === null
    ? f.kind === 'model' ? '显式留空' : f.nil || '不限'
    : f.kind === 'model'
    ? namesFor(x) || (x.count ? x.count + ' 个候选' : roleSource(x))
    : f.kind === 'texts'
    ? x.length
      ? x.length + ' 条'
      : '空列表'
    : typeof x === 'boolean'
    ? x
      ? '开启'
      : '关闭'
    : x + (f.unit ? (f.unit === '%' ? '%' : ' ' + f.unit) : '')
const compareValue = (p, f) => (f.kind === 'texts' ? JSON.stringify(get(p, f)) : display(p, f))
const display = (p, f) =>
  f.kind === 'track' && !get(p, f)
    ? Object.keys(p.tracks).length
      ? '未指定'
      : '平台默认'
    : raw(get(p, f), f)
const repoOpts = (a) => a.view.repos.map((p) => [p.id, uniqueRepo(a.data, p.id)])
const srcTone = (s) => ({ 个人: 'blue', 工程: 'violet', 登记: 'teal', 未核实: 'amber' }[s] || 'muted')
const srcLabel = (s) =>
  s === '沿用 stage'
    ? '沿用通用阶段'
    : s === '登记'
    ? '仓库登记'
    : s === '内置'
    ? '内置默认'
    : s === '工程'
    ? '工程覆盖'
    : s === '个人'
    ? '个人偏好'
    : s
export function searchSetting(p, f) {
  if (!f.prop && !p.config?.ok) return '需核查配置'
  const value = display(p, f),
    origin = srcLabel(source(p, f))
  return origin === value ? value : value + ' · ' + origin
}
const keyOf = draftKey
function configFile(a, p, layer) {
  return displayPath(fileLayer(a.data, p, layer), a)
}
function cardEdit(a, p, item, layer, tier = '') {
  if (item.key === 'follow.mode' && (!p.isBase || !a.data.directory?.fields[item.key] || !p.config.ok)) return
  if (item.kind === 'track' && !Object.keys(p.tracks).length) {
    a.modal('tool', {
      c: {
        ...commands.find(c => c.cmd === 'loop config template --scope json'),
        name: '配置分支轨道',
        desc: '在该工程的登记项中增加 tracks。每轨起点 base 必填，测试分支 test 可选，release 省略时沿用起点规则。',
      },
    })
    return
  }
  a.modal('edit', { repo: p, item, layer: item.only || layer || (p.isBase ? '个人' : '工程'), tier })
}
const cs = (s) => (
  <span class={'source ' + srcTone(s)}>
    <i />
    {srcLabel(s)}
  </span>
)
function ComparePrefs({ a, p, list, select, mode }) {
  const find = useRef(null)
  const [q, query] = usePageValue(a, 'q-' + mode, '')
  const repos = a.view.repos
  const [kind, filter] = usePageValue(a, 'compare-' + mode, '')
  const verified = (f) => repos.filter((r) => r.config.ok && source(r, f) !== '未核实')
  const valueDiff = (f) => new Set(verified(f).map((r) => compareValue(r, f))).size > 1
  const compareMode = mode === 'diff'
  const withDifferentValues = compareMode ? list.filter(valueDiff).length : 0
  const byValue = compareMode && withDifferentValues > 0 && list.length !== withDifferentValues
  const groups = compareMode
    ? byValue
      ? [
          ['values', '生效值不同 · ' + withDifferentValues],
          ['origins', '仅来源不同 · ' + (list.length - withDifferentValues)],
        ]
      : []
    : [...new Set(list.map((f) => f.tab))].map((t) => [t, t])
  const filterKey = groups.some(([k]) => k === kind) ? kind : ''
  const fieldKind = (f) => (!compareMode ? f.tab : valueDiff(f) ? 'values' : 'origins')
  const rows = list.filter(
    (f) =>
      (!filterKey || fieldKind(f) === filterKey) &&
      includes([f.key, f.tab, f.label, f.group, ...verified(f).map((r) => compareValue(r, f))].join(' '), q)
  )
  if (compareMode) rows.sort((x, y) => Number(valueDiff(y)) - Number(valueDiff(x)))
  return (
    <section class="stack g12">
      <div class="wrap g12 prefs-filter">
        {groups.length > 1 && (
          <ButtonSelect
            label={compareMode ? '差异类型' : '筛选偏好类别'}
            value={filterKey}
            options={[['', compareMode ? '全部差异' : '全部类别'], ...groups]}
            onChange={filter}
          />
        )}
        {(q || filterKey) && (
          <span class="small" role="status">
            {rows.length} 项
          </span>
        )}
        {list.length > 0 && (
          <label class="inputWithI">
            <I n="search" size={16} />
            <input
              type="search"
              ref={find}
              aria-label="比较偏好"
              placeholder="查名称、值或字段"
              value={q}
              onInput={(e) => query(e.currentTarget.value)}
            />
          </label>
        )}
      </div>
      {rows.length > 0 ? (
        <div class="matrixWrap cmpWrap box">
          <table class="matrix cmp">
            <thead>
              <tr>
                <th>配置项</th>
                {repos.map((r) => (
                  <th key={r.id}>
                    <button class="repoName" title={r.id} onClick={() => select(r.id)}>
                      <ProjectMark id={r.id} size={20} />
                      <span class="clip">{uniqueRepo(a.data, r.id)}</span>
                      {r.id === p.id && <I n="check" cl="tinted blue" size={14} />}
                    </button>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((f) => (
                <tr key={f.key}>
                  <td>
                    <button
                      class="cmp-label"
                      title={f.key}
                      onClick={() => a.go('settings', { tab: f.tab, repo: p.id, highlight: f.key })}
                    >
                      <b>{f.label}</b>
                      <small>{compareMode && !valueDiff(f) ? '同值 · 不同来源' : f.tab}</small>
                    </button>
                  </td>
                  {repos.map((r) => {
                    const origin = source(r, f),
                      known = r.config.ok && origin !== '未核实'
                    return (
                      <td key={r.id}>
                        {known ? (
                          <button
                            class={'cmp-value ' + srcTone(origin)}
                            onClick={() => cardEdit(a, r, f)}
                            aria-label={
                              uniqueRepo(a.data, r.id) +
                              ' ' +
                              f.label +
                              ' ' +
                              display(r, f) +
                              ' ' +
                              srcLabel(origin)
                            }
                            title={f.key + ' · 查看与调整'}
                          >
                            <b>{display(r, f)}</b>
                            <small>
                              {origin === '工程' &&
                              (r.config.same_value?.includes(f.key) || fileEntry(r, f, '个人', origin, get(r, f))?.note === '工程同值') ? (
                                <span class="tinted violet">工程固定同值</span>
                              ) : (
                                cs(origin)
                              )}
                            </small>
                          </button>
                        ) : (
                          <span class="sub">{r.config.ok ? '来源未核实' : '需核查'}</span>
                        )}
                      </td>
                    )
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <Empty
          icon="tune"
          title={q ? '没有匹配的偏好' : mode === 'prefs' ? '未识别到显式偏好' : '可核实的偏好暂无差异'}
          desc={
            q
              ? '换一个关键词或清除筛选。'
              : mode === 'prefs'
              ? '请在文件与覆盖中核对配置来源。'
              : '当前比较范围内没有需要展开的差异。'
          }
        >
          {q && (
            <Button
              cl="sm"
              onClick={() => {
                query('')
                find.current?.focus()
              }}
            >
              清除筛选
            </Button>
          )}
        </Empty>
      )}
      {repos.some((r) => !r.config.ok || Object.values(r.config.sources).includes('未核实')) && (
        <Note tone="amber">部分字段的值或来源未核实，未纳入差异判定。</Note>
      )}
    </section>
  )
}
function Essentials({ a, p }) {
  const b = personalContext(a.data),
    one = singleRepo(a)
  const repo = one?.id
  const roles = b.config.models,
    delivery = roles.delivery
  const stops = flowStops(p)
  const names = stops.confirm.map((k) => k.split('.')[1])
  const gates = stops.gate.map((k) => k.substring(k.indexOf('.') + 1).replace(/^进入/, ''))
  const field = (k) => configItems.find((f) => f.key === k)
  const value = (k) => display(field(k).only === '个人' ? b : p, field(k))
  const go = (tab, opts = {}) => a.go('settings', { tab, ...opts })
  const row = (icon, label, tab, content, action, opts = {}) => (
    <button class="essential" onClick={() => go(tab, opts)}>
      <span class="essential-key">
        <I n={icon} size={18} />
        <b>{label}</b>
      </span>
      <span class="essential-value">{content}</span>
      <span class="essential-go">
        {action}
        <I n="right" size={14} />
      </span>
    </button>
  )
  return (
    <div class="stack g12">
      <div class="between wrap">
        <div class="line g8">
          <h2>{p.isBase ? '我的默认设置' : uniqueRepo(a.data, p.id) + ' 的设置'}</h2>
        </div>
        <div class="wrap g12">
          <button class="link f13" onClick={() => go('文件与覆盖', { expandFile: '个人', raw: true })}>
            <I n="file" size={15} />
            个人偏好原文
          </button>
          {one && (
            <button class="link f13" onClick={() => go('文件与覆盖', { repo, expandFile: '工程' })}>
              对照工程设置
            </button>
          )}
          <button class="link f13" onClick={() => go('提示词')}>
            <I n="book" size={15} />
            阅读 Hints
          </button>
        </div>
      </div>
      <section class="box essentials">
        {row(
          'cpu',
          '角色模型',
          models,
          <>
            <span class="essential-model">
              <span>阶段交付</span>
              <b>
                {delivery?.candidates?.[0]?.model || (delivery?.count ? '名称未采集' : roleSource(delivery))}
              </b>
              {delivery?.count > 1 && <span class="more-models">+{delivery.count - 1}</span>}
            </span>
            <span class="sub">
              {Object.values(roles).filter((m) => m.source === '个人').length} / {Object.keys(slots).length}{' '}
              个角色单独设置
            </span>
          </>,
          '查看分工',
          { highlight: 'models.delivery' }
        )}
        {row(
          'branch',
          '确认与流程',
          flow,
          p.config.ok ? (
            <>
              <span>
                需确认　<b>{names.join('、') || '未指定'}</b>
              </span>
              <span class="sub">{gates.length ? `${gates.join('、')}前停下` : '阶段自动衔接'}</span>
            </>
          ) : (
            '偏好需核实'
          ),
          '查看停点'
        )}
        {row(
          'run',
          '并发与巡检',
          limits,
          <>
            <span>
              全机主线　<b>{value(mainLimit)}</b>
            </span>
            <span>
              单组　<b>{value(groupLimit)}</b>
            </span>
            <span>
              巡检间隔　<b>{value('patrol.interval_minutes')}</b>
            </span>
          </>,
          '查看名额'
        )}
      </section>
    </div>
  )
}
function ConfigSummary({ a, p, select }) {
  const keys = ['confirm.需求设计', 'gates.进入环境验证', 'review_limit', 'patrol.interval_minutes', 'retro']
  const cellValue = (r, f) => {
    const text = display(r, f)
    if (f.key === 'confirm.需求设计') return { 开: '需确认', 关: '自动继续' }[text] || text
    if (f.key === 'gates.进入环境验证') return { 停: '进入前停下', 自动: '自动进入' }[text] || text
    return text
  }
  const cols = keys.map((k) => configItems.find((it) => it.key === k))
  const [chosenMode, setMode] = usePageValue(a, 'mode', a.opts.summaryMode || 'core')
  const mode = a.view.repos.length < 2 && chosenMode === 'diff' ? 'core' : chosenMode
  const compare = a.opts.compare
  const target = useRef(null)
  useEffect(() => {
    if (!a.returning && compare && mode === 'core' && target.current) {
      target.current.scrollIntoView({ block: 'nearest', inline: 'center' })
      target.current.focus({ preventScroll: true })
    }
  }, [compare, mode, a.opts])
  const fields = configItems.filter((f) => !f.prop),
    repos = a.view.repos.filter((p) => p.config.ok)
  const prefs = fields.filter((f) => repos.some((r) => ['工程', '个人'].includes(source(r, f))))
  const diff = fields.filter(
    (f) =>
      new Set(
        repos.filter((r) => source(r, f) !== '未核实').map((r) => source(r, f) + '|' + compareValue(r, f))
      ).size > 1
  )
  const modes = [
    ['core', '常用'],
    ['prefs', '已设偏好 ' + prefs.length],
    ...(a.view.repos.length > 1 ? [['diff', '工程差异 ' + diff.length]] : []),
  ]
  return (
    <div class="stack g20">
      <Essentials a={a} p={p} />
      <div class="between wrap">
        <div class="wrap g12">
          <h2>{p.isBase ? '各工程生效值' : '本仓生效值'}</h2>
          <Segments label="查看配置" values={modes} value={mode} onChange={setMode} />
        </div>
        {mode === 'core' && <div class="wrap g12">{['内置', '个人', '工程'].map((s) => cs(s))}</div>}
      </div>
      {mode === 'core' ? (
        <>
          <div class="matrixWrap box">
            <table class="matrix">
              <thead>
                <tr>
                  <th>工程</th>
                  {['设计完成后', '环境验证', '审稿上限', '巡检间隔', '收尾复盘'].map((s, index) => (
                    <th key={s} class={cols[index].key === compare ? 'comparing' : ''}>
                      {s}
                    </th>
                  ))}
                  <th>工程偏好</th>
                </tr>
              </thead>
              <tbody>
                {a.view.repos.map((r) => (
                  <tr key={r.id} class={r.id === p.id ? 'current' : ''}>
                    <td>
                      <button
                        title={'查看 ' + r.id + ' 的偏好'}
                        class="repoName"
                        onClick={() => select(r.id)}
                      >
                        <ProjectMark id={r.id} size={23} />
                        <span class="clip">{uniqueRepo(a.data, r.id)}</span>
                        {r.id === p.id && <I n="check" size={14} cl="tinted blue" />}
                      </button>
                    </td>
                    {cols.map((f) => {
                      const s = source(r, f)
                      return (
                        <td key={f.key} class={f.key === compare ? 'comparing' : ''}>
                          <button
                            ref={
                              r.id === (a.opts.repo || a.view.repos[0]?.id) && f.key === compare
                                ? target
                                : undefined
                            }
                            class={'tableValue ' + srcTone(s)}
                            aria-label={
                              uniqueRepo(a.data, r.id) +
                              ' ' +
                              f.label +
                              ' ' +
                              cellValue(r, f) +
                              ' ' +
                              srcLabel(s)
                            }
                            title={srcLabel(s) + ' · ' + f.key + ' = ' + display(r, f)}
                            onClick={() => cardEdit(a, r, f)}
                          >
                            <i />
                            {cellValue(r, f)}
                          </button>
                        </td>
                      )
                    })}
                    <td>
                      {!r.config.ok ? (
                        <Pill tone="amber">需核查</Pill>
                      ) : Object.values(r.config.sources).includes('工程') ? (
                        <button
                          class="link"
                          title="查看各层覆盖值"
                          onClick={() => a.config('文件与覆盖', r.id)}
                        >
                          固定 {Object.values(r.config.sources).filter((s) => s === '工程').length} 项
                        </button>
                      ) : (
                        <span class="line status-ok">
                          <I n="ok" size={15} />
                          沿用默认
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      ) : (
        <ComparePrefs key={mode} {...{ a, p, mode, select }} list={mode === 'prefs' ? prefs : diff} />
      )}
      <div class="wrap" style={{ justifyContent: 'flex-end' }}>
        <Button
          cl="ghost"
          icon="terminal"
          onClick={() =>
            a.modal('tool', {
              c: {
                ...commands.find(c => c.cmd === 'loop config check --repo-dir . --json'),
                name: '校验配置',
                desc: '在目标仓的主检出执行，确认该仓的生效值与冲突。',
              },
            })
          }
        >
          校验命令
        </Button>
      </div>
    </div>
  )
}
function FieldRow({ a, p, f }) {
  const src = source(p, f),
    highlight = a.opts.highlight === f.key
  const dirty = Object.values(a.edits).find((d) => d.key === f.key && (d.layer === '个人' || d.id === p.id))
  const ref = useRef(null)
  useEffect(() => {
    if (!a.returning && highlight && ref.current) {
      ref.current.scrollIntoView({ block: 'center' })
      ref.current.querySelector('button')?.focus({ preventScroll: true })
    }
  }, [highlight, a.opts])
  return (
    <div class={'ruleRow ' + (highlight ? 'focused' : '')} ref={ref}>
      <button class="fieldline" onClick={() => cardEdit(a, p, f)}>
        <span class="grow">
          <b>{f.label}</b>
          <small>{f.help || f.key}</small>
        </span>
        {dirty ? <Pill tone="blue">有草稿</Pill> : cs(src)}
        <strong>{display(p, f)}</strong>
        <I n={f.lock ? 'lock' : 'right'} size={15} />
      </button>
    </div>
  )
}
function Registry({ a }) {
  const [key, choose] = usePageValue(a, 'registry-field', a.opts.highlight || 'default_track')
  const fields = configItems.filter((f) => f.tab === infra).reverse()
  const field = fields.find((f) => f.key === key) || fields[0]
  const options = fields.map((f) => [f.key, f.label])
  const enabled = a.view.repos.filter((p) => get(p, field) === true).length
  const isTrack = field.kind === 'track'
  const candidates = a.view.repos.filter((p) => Object.keys(p.tracks).length).length
  const result = isTrack ? candidates + ' 个工程有分支轨道' : enabled + ' 个工程已开启'
  return (
    <div class="stack registry-list" aria-label={'比较 · ' + field.label}>
      <div class="between wrap">
        <h2>已登记的仓库</h2>
        <Segments
          cl="registry-keys"
          label="比较工程登记项"
          values={options}
          value={field.key}
          onChange={choose}
        />
      </div>
      <div class="between wrap">
        <span class="sub f13">{isTrack ? '选择工程查看主检出、分支与合并约束' : field.help}</span>
        <small role="status">{result}</small>
      </div>
      <div class="box project-register">
        {a.view.repos.map((repo) => (
          <button
            key={repo.id}
            onClick={() => a.choose('r:' + repo.id, 'settings', { tab: infra, highlight: field.key })}
          >
            <ProjectMark id={repo.id} size={28} />
            <span class="stack g4 grow">
              <b>{uniqueRepo(a.data, repo.id)}</b>
              <small>{displayPath(repo.path, a)}</small>
            </span>
            <span>{repo.forge === 'github' ? 'GitHub' : repo.forge === 'gitlab' ? 'GitLab' : '自动'}</span>
            <span class={'register-value ' + (!isTrack && get(repo, field) ? 'tinted blue' : '')}>
              <span class="reg-label">{isTrack && Object.keys(repo.tracks).length ? '默认轨道 · ' : ''}</span>
              {display(repo, field)}
            </span>
            <I n="right" size={14} />
          </button>
        ))}
      </div>
      <div class="between wrap">
        <small>
          本机登记文件　<code>{displayPath(a.data.configPath, a)}</code>
        </small>
        <Button cl="ghost" icon="folder" onClick={() => a.go('repos')}>
          工程管理
        </Button>
      </div>
    </div>
  )
}
function Profile({ a, p, tab }) {
  const kit = { get, source, raw, display, configItems, cardEdit, cs }
  if (tab === infra) {
    if (!singleRepo(a)) return <Registry a={a} />
    return (
      <div class="stack g20">
        <Infra {...{ a, p }} />
        <div class="box rows">
          {configItems
            .filter((f) => f.tab === infra)
            .map((f) => (
              <FieldRow key={f.key} {...{ a, p, f }} />
            ))}
        </div>
      </div>
    )
  }
  if (!p.config.ok)
    return (
      <Empty icon="alert" title="暂无可靠的生效值" desc="请选择能够完成配置校验的工程，也可以先查看原文。">
        <Button cl="outline" onClick={() => a.config('文件与覆盖')}>
          查看偏好
        </Button>
      </Empty>
    )
  if (tab === flow) return <Process {...{ a, p, kit }} />
  if (tab === limits) return <Limits {...{ a, p, kit }} />
  if (tab === follow) return <Follow {...{ a, p, kit }} />
  return null
}
function Infra({ a, p }) {
  const [which, track] = usePageValue(a, 'track-' + p.id, p.track || Object.keys(p.tracks)[0])
  const branches = p.tracks[which]
  const show = (v) => (Array.isArray(v) ? v.join('、') : v)
  return (
    <>
      <div class="rows box">
        <Row name="登记文件">
          <code>{displayPath(a.data.configPath, a)}</code>
        </Row>
        <Row name="主检出">
          <code>{displayPath(p.path, a)}</code>
        </Row>
        <Row name="仓库与平台">
          {p.id} · {p.forge}
        </Row>
        <Row name="账号">{p.owner}</Row>
        <Row name="工程组">{p.groups.join('、') || '未分组'}</Row>
        <Row name="必需检查">{p.ci?.join('、') || '请核对平台保护规则'}</Row>
        <Row name="合并方式">{p.method || '未显式设置'}</Row>
      </div>
      {branches && (
        <section class="stack g12">
          <div class="between">
            <h3>轨道规则</h3>
            <ButtonSelect
              label="查阅轨道"
              value={which}
              options={Object.keys(p.tracks).map((k) => [k, k])}
              onChange={track}
            />
          </div>
          <div class="branch-flow">
            {[
              ['base', '起点'],
              ['test', '联调'],
              ['release', '发布目标'],
            ].map(([k, n]) => (
              <div>
                <small>{n}</small>
                <b>{show(branches[k]) || (k === 'test' ? '未设' : '沿用起点规则')}</b>
                {branches['default_' + k] && <small>默认 {branches['default_' + k]}</small>}
              </div>
            ))}
          </div>
        </section>
      )}
      <Code caption="查看登记结构与轨道模板" text="loop config template --scope json" />
    </>
  )
}
export function Settings({ a }) {
  const tab = a.opts.tab || '总览',
    p = settingsContext(a, tab)
  const drafts = Object.values(a.edits)
  const jump = (tab, repo) => {
    a.options({ tab, repo })
    document.querySelector('main')?.scrollTo({ top: 0 })
  }
  const select = (repo) => a.choose('r:' + repo, 'settings', { tab, repo })
  if (!p) return <Empty title="此范围未登记工程" />
  return (
    <div class="settings stack g20">
      {!__REPLAY__ && a.data.recovery && <section class="box stack g12">
        <h3>上次保存中断或未完成 · 已重新核对文件</h3>
        <Results result={a.data.recovery} />
        <small>请核对当前配置，仅重新编辑未完成项。</small>
      </section>}
      <div class="config-head">
        <TabStrip label="配置分类">
          {tabs.map((t) => (
            <button key={t} aria-pressed={t === tab} onClick={() => jump(t, singleRepo(a)?.id)}>
              {{ 提示词: '提示词 Hints', 文件与覆盖: '偏好与原文' }[t] || t}
            </button>
          ))}
        </TabStrip>
      </div>
      {tab === '总览' ? (
        <ConfigSummary key="summary" {...{ a, p, select }} />
      ) : tab === models && p.config.ok ? (
        <Roles a={a} p={p} items={configItems.filter((f) => f.kind === 'model')} edit={cardEdit} />
      ) : ['文件与覆盖', '提示词'].includes(tab) ? (
        <Library
          a={a}
          key={tab}
          hints={tab === '提示词'}
          kit={{ displayPath, configItems, source, get, raw, cardEdit, cs }}
        />
      ) : (
        <>
          {!p.config.ok && <Note tone="amber">未通过或无法完成校验。请在主检出核实后再调整。</Note>}
          <Profile key={p.id + tab} {...{ a, p, tab }} />
        </>
      )}
      {drafts.length > 0 && (
        <div class="dirty-bar">
          <span>
            <b>{drafts.length} 项调整</b> · 尚未写入
          </span>
          <Button cl="primary" icon="review" onClick={() => a.modal('preview')}>
            预览变更
          </Button>
        </div>
      )}
    </div>
  )
}

function TextListEditor({ value, change }) {
  const panel = useRef(null),
    moveTo = useRef(null)
  const items = Array.isArray(value) ? value : []
  useLayoutEffect(() => {
    if (moveTo.current === null) return
    const inputs = panel.current.querySelectorAll('textarea')
    const target =
      inputs[Math.min(moveTo.current, inputs.length - 1)] || panel.current.querySelector('.add-text')
    target?.focus()
    moveTo.current = null
  }, [items.length])
  return (
    <div ref={panel} class="probe-list">
      {items.map((v, n) => (
        <div class="probe-input" key={n}>
          <span>{n + 1}</span>
          <textarea
            data-first={n === 0 || undefined}
            rows="2"
            aria-label={'第 ' + (n + 1) + ' 条提示'}
            value={v}
            onInput={(e) => change(items.map((old, i) => (i === n ? e.currentTarget.value : old)))}
          />
          <IconButton
            label={'删除第 ' + (n + 1) + ' 条提示'}
            icon="trash"
            onClick={() => {
              moveTo.current = n
              change(items.filter((_, i) => i !== n))
            }}
          />
        </div>
      ))}
      {!items.length && <p class="sub f13">空列表会固定为零条。移除本层设置后才会恢复继承。</p>}
      <Button
        cl="sm add-text"
        icon="plus"
        onClick={() => {
          moveTo.current = items.length
          change([...items, ''])
        }}
      >
        添加提示
      </Button>
    </div>
  )
}
function validate(f, v, p, a) {
  if (v === undefined) return '请先填写目标层的新值。'
  if (f.kind === 'texts' && (!Array.isArray(v) || v.some((x) => !x.trim())))
    return '每条提示都需要内容，请补全或删除空白项。'
  if (f.kind === 'number' && v !== null) {
    if (!Number.isSafeInteger(v) || v < f.min || (f.max != null && v > f.max))
      return '请输入' + (f.max ? f.min + ' 至 ' + f.max + ' 的' : '不小于 ' + f.min + ' 的') + '整数。'
    if ([mainLimit, groupLimit].includes(f.key)) {
      const other = (k) => {
        const pending = a.edits[keyOf(p, '个人', k)]
        return pending ? (pending.remove ? null : pending.value) : valueAt(p.config.effective, k)
      }
      const main = f.key === mainLimit ? v : other(mainLimit),
        group = f.key === groupLimit ? v : other(groupLimit)
      if (main != null && group != null && group > main)
        return '单组上限不能超过全机上限（' + main + '）。请先调整另一项。'
    }
  }
  if (
    f.kind === 'hours' &&
    (!/^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$/.test(v) || v.slice(0, 5) >= v.slice(6))
  )
    return '请输入同一天的起止时段，例如 09:00-20:00。'
  if (f.kind === 'model' && v !== null) {
    const pool = modelList(v)
    if (pool.some((m) => /^:|:$|:\s/.test(m.model)))
      return '候选标识不能以冒号开头或结尾，也不能在冒号后紧接空格。'
    if (!pool.length || pool.some((m) => !m.model) || new Set(pool.map((m) => m.model)).size !== pool.length)
      return '请给每个候选填写不同的模型标识。'
  }
  if (f.kind === 'track' && !Object.hasOwn(p.tracks, v)) return '请选择已登记的轨道。'
  return ''
}
function TrialStatus({ trial }) {
  if (!trial) return null
  if (trial.error) return <Note tone="amber">{trial.error}</Note>
  return <small role="status">{trial.pending ? '正在试算…' : '已由本机引擎试算'}</small>
}

function Impact({ a, p, f, trial, edits = a.edits, expanded = false, tier: offeredTier = '' }) {
  const [chosen, pick] = useState(null)
  if (trial?.pending || trial?.error) return null
  const local = Object.values(edits).filter((d) => d.key === f.key && d.layer !== '个人')
  const personal = !!edits[keyOf(p, '个人', f.key)]
  if (f.kind === 'model') {
    const k = roleKey(f)
    const base = personalContext(a.data)
    const now = base.config.models[k]
    const later = trial ? trial.models[k] : modelAfter(base, k, edits)
    const followers = k === 'stage' ? stageOverrides(trial?.models || base.config.models, trial ? {} : edits) : []
    return (
      <div class="impact-model">
        {expanded && (
          <div class="model-diff">
            {[
              [now, '当前'],
              [later, '预览'],
            ].map(([entry, t]) => (
              <div key={t}>
                <span class="sub">
                  {t} · {roleSource(entry)}
                </span>
                {entry?.candidates?.length ? (
                  entry.candidates.map((c, n) => (
                    <div key={n}>
                      <b>
                        {n + 1}. {c.model}
                      </b>
                      {c.use && <p>{c.use}</p>}
                    </div>
                  ))
                ) : (
                  <b>{raw(entry, f)}</b>
                )}
              </div>
            ))}
          </div>
        )}
        {(expanded || followers.length > 0) && (
          <p class="f13 sub">
            <I n="monitor" size={15} />
            {expanded ? '本机各工程 · 仅影响后续会话' : ''}
            {trial && k === 'subagent' && ' · 仅用于' + later.methods.map(role => slots[role]).join('、') + '的本地方法包'}
            {followers.length ? '　跟随调整 · ' + followers.map((k) => slots[k]).join('、') : ''}
          </p>
        )}
      </div>
    )
  }
  const all = trial ? trialRows(a.data, trial, f.key) : impactFor(a.data, edits, f, get, source)
  const prefs = trial || personal ? all : all.filter((x) => local.some((d) => d.id === x.repo.id))
  const tiers = f.tab === flow ? Object.keys(presets) : []
  const opened = offeredTier || Object.values(edits).find((d) => d.key === f.key && d.tier)?.tier
  const trials = tiers.map((t) => ({
    t, rows: trial ? trialRows(a.data, trial, f.key, t) : prefs.map((r) => routeImpact(r, f.key, t)),
  }))
  const different = trials.filter((s) =>
    s.rows.some(
      (r, i) =>
        r.reason !== 'unknown' &&
        (!sameValue(r.before, prefs[i].before) || !sameValue(r.after, prefs[i].after))
    )
  )
  const meaningful = different.find((s) => s.rows.some((r, i) => r.changed && !prefs[i].changed))
  const showTiers = (trial && tiers.length > 0) || !!opened || different.length > 0
  const tier = showTiers ? chosen ?? opened ?? meaningful?.t ?? '' : ''
  const rows = trials.find((s) => s.t === tier)?.rows || prefs
  const projected = (value) => raw(value, f)
  const { changed, kept, unknown, sourceOnly } = impactSummary(rows)
  if (!rows.length) return null
  return (
    <div class="impact-list">
      <div class="between wrap">
        <b>{tier ? tier + ' · 新路线' : '工程影响'}</b>
        <small>
          {changed} 个工程的值会变{kept ? ' · ' + kept + ' 个不变' : ''}
          {sourceOnly ? '（其中 ' + sourceOnly + ' 个仅换来源）' : ''}
          {unknown ? ' · ' + unknown + ' 个待核实' : ''}
        </small>
      </div>
      {showTiers && (
        <Segments
          label="试算依据"
          value={tier}
          values={[['', '偏好值'], ...tiers.map((t) => [t, t])]}
          onChange={pick}
        />
      )}
      {f.kind === 'texts' &&
        expanded &&
        rows
          .filter(
            (r, n, all) =>
              r.changed &&
              all.findIndex(
                (x) => x.changed && sameValue(x.before, r.before) && sameValue(x.after, r.after)
              ) === n
          )
          .map((r) => (
            <div class="model-diff" key={r.repo.id}>
              {[
                [r.before, '当前'],
                [r.after, '预览'],
              ].map(([list, title]) => (
                <div key={title}>
                  <span class="sub">{title}</span>
                  {list?.length
                    ? list.map((text, n) => (
                        <p key={n}>
                          {n + 1}. {text}
                        </p>
                      ))
                    : raw(list, f)}
                </div>
              ))}
            </div>
          ))}
      {rows.map((r) => (
        <div class="impact-row" key={r.repo.id}>
          <span class="line">
            <ProjectMark id={r.repo.id} size={19} />
            <span class="clip" title={r.repo.id}>
              {uniqueRepo(a.data, r.repo.id)}
            </span>
            {trial && !a.view.repos.some(p => p.id === r.repo.id) && <small>筛选外</small>}
          </span>
          {r.reason === 'unknown' ? (
            <span class="tinted amber">未核实</span>
          ) : (
            <span class="line wrap">
              {r.changed && (
                <>
                  <span class="sub">
                    {f.kind === 'texts' && r.before?.length === r.after?.length
                      ? '内容调整'
                      : projected(r.before)}
                  </span>
                  <I n="arrow" size={13} />
                </>
              )}
              <b class={r.after === undefined ? 'tinted amber' : r.changed ? 'tinted blue' : ''}>
                {r.after === undefined ? '回退值待校验' : projected(r.after)}
              </b>
            </span>
          )}
          <small>
            {r.reason === 'unknown'
              ? '需校验'
              : tier && r.origin === tier
              ? '档位预设'
              : r.reason === '固定'
              ? '工程固定'
              : r.reason === '指定' && !r.changed
              ? '固定同值'
              : r.reason === '恢复'
              ? '恢复继承'
              : r.origin === '个人'
              ? '沿用个人'
              : srcLabel(r.origin)}
          </small>
        </div>
      ))}
      {!personal && all.length > rows.length && <small>其他 {all.length - rows.length} 个工程不变</small>}
    </div>
  )
}
function ScopeSentence({ p, layer, a, f, edits, trial }) {
  if (layer === '登记') return <span>本机登记 · {uniqueRepo(a.data, p.id)}</span>
  if (layer === '工程')
    return <span>{uniqueRepo(a.data, p.id)} · 工程文件共享后，采用该文件的成员也会受影响。</span>
  if (f.kind === 'model') return <span>个人模型 · 本机所有工程共用</span>
  if (trial?.pending || trial?.error) return <span>我的个人默认 · 本机所有未单独设置的工程</span>
  const result = trial ? trialRows(a.data, trial, f.key) : impactFor(a.data, edits, f, get, source)
  const fixed = result.filter((r) => r.origin === '工程').map((r) => r.repo)
  const count = result.filter((r) => ['内置', '个人'].includes(r.origin)).length
  const unknown = result.length - fixed.length - count
  return (
    <span>
      本机默认 · {count} 个工程沿用{fixed.length ? ' · ' + fixed.length + ' 个工程单独设置' : ''}
      {unknown ? ' · ' + unknown + ' 个待核实' : ''}
    </span>
  )
}
export function ConfigEdit({ a, repo: p, item: f, layer: forcedLayer, tier: enteredTier, close }) {
  const src = source(p, f),
    original = get(p, f),
    layer0 = f.only || (p.isBase ? '个人' : '工程')
  const oneLayer = f.only || (p.isBase ? '个人' : null)
  const [layer, setLayer] = useState(oneLayer || forcedLayer || layer0)
  const conflict = p.config.overrides?.[f.key]
  const tier = enteredTier || a.edits[keyOf(p, layer, f.key)]?.tier || ''
  const preset = resolveRoute(f.key, tier, undefined, '内置').value
  const standard = tier ? preset : builtIn(a.data, f.key)
  const origin = tier && resolveRoute(f.key, tier, original, src).source === tier ? '内置' : src
  const targetValue = (l) => {
    const entry = layerValue(p, f, l, src, original)
    if (f.kind === 'model' && p.config.declarations?.[f.key] === null) return { value: null, present: true }
    if (tier && entry.present === false && (src === '内置' || (src === '工程' && l === '个人')))
      return { ...entry, value: preset }
    if (l === '个人' && entry.present === false && entry.value === undefined && standard !== undefined)
      return { ...entry, value: standard }
    return entry
  }
  const base = (l) => targetValue(l).value
  const target = targetValue(layer)
  const old = a.edits[keyOf(p, layer, f.key)]
  const valueIn = (l) => {
    const d = a.edits[keyOf(p, l, f.key)]
    return d ? d.value : base(l)
  }
  const [v, set] = useState(valueIn(layer)),
    [remove, reset] = useState(old?.remove || false),
    [explicit, fixValue] = useState(false)
  const local = useRef({})
  const switchLayer = (l) => {
    if (l === layer) return
    local.current[layer] = { v, remove, explicit }
    fixValue(local.current[l]?.explicit || false)
    setLayer(l)
    set(local.current[l] ? local.current[l].v : valueIn(l))
    reset(local.current[l]?.remove ?? a.edits[keyOf(p, l, f.key)]?.remove ?? false)
    warning(false)
  }
  const [warn, warning] = useState(false)
  const change = (next) => {
    set(next)
    fixValue(false)
    warning(false)
  }
  function changeAt(l, { v, remove, explicit }) {
    const key = keyOf(p, l, f.key),
      prev = a.edits[key],
      file = fileLayer(a.data, p, l)
    const initial = targetValue(l)
    const { value, dirty, revert } = draftValue(f, v, initial, prev, remove, explicit)
    const before =
      initial.present === null
        ? '本层原值未核实'
        : tier && initial.present === false
        ? '未设置'
        : l === '个人' && src === '工程'
        ? initial.present
          ? raw(initial.value, f)
          : '未设置'
        : display(p, f) + (initial.present ? '' : ' · 继承')
    const after = remove
      ? '移除本层设置'
      : f.kind === 'model' && v !== null
      ? modelList(v)
          .map((c) => c.model)
          .join(' → ')
      : raw(value, f)
    const err = !file ? '未采集到目标文件位置。' : remove ? '' : validate(f, value, p, a)
    return {
      key,
      dirty,
      err,
      revert,
      file,
      draft: {
        id: p.id,
        label: f.label,
        kind: f.kind,
        key: f.key,
        layer: l,
        tier,
        value,
        before,
        after,
        file,
        remove,
      },
    }
  }
  const active = changeAt(layer, { v, remove, explicit }),
    { err } = active,
    file = displayPath(active.file, a)
  const canFix =
    !old &&
    !remove &&
    target.present === false &&
    target.value !== undefined &&
    (f.kind === 'model'
      ? Array.isArray(v) && v.length > 0 && JSON.stringify(v) === JSON.stringify(target.value)
      : sameValue(active.draft.value, target.value))
  const other = layer === '个人' ? '工程' : '个人'
  const hidden = !oneLayer && local.current[other] ? changeAt(other, local.current[other]) : null
  const pending = [active, hidden].filter((c) => c?.dirty)
  const canSave = pending.length > 0 && pending.every((c) => !c.err) && !f.lock && p.config.ok
  const edits = { ...a.edits }
  for (const c of pending) {
    if (c.revert) delete edits[c.key]
    else if (!c.err) edits[c.key] = c.draft
  }
  const affectedEdits = Object.values(edits).some((d) => d.key === f.key)
  const trial = useTrial(a.data, !f.prop && !err && !hidden?.err && affectedEdits ? edits : {})
  const ready = canSave && !trial?.pending && !trial?.error
  const currentFile = ['个人', '工程', '登记'].includes(src)
    ? configFile(a, p, src)
    : src === '沿用 stage'
    ? a.data.personalPath
    : null
  function save() {
    if (!ready) return
    a.edit(edits)
    if (Object.keys(edits).length) a.modal('preview', { registration: f.prop ? p.id : '' })
    else {
      close()
      a.notify('草稿已恢复至原值')
    }
  }
  const dismiss = () => {
    if (!warn && pending.length) {
      warning(true)
      return
    }
    close()
  }
  return (
    <Dialog label={f.label} close={dismiss} cl={'edit-modal ' + (f.kind === 'model' ? 'edit-model' : '')}>
      <DialogTitle close={dismiss} label={(f.lock ? '查看' : '调整') + ' · ' + f.label} />
      <div class="dialog-body stack">
        {(standard === undefined || f.prop) && f.kind !== 'model' && (
          <div class="current-value">
            <span class="sub">{p.isBase ? '本机默认' : uniqueRepo(a.data, p.id)}</span>
            <b>{display(p, f)}</b>
            {cs(src)}
          </div>
        )}
        {standard !== undefined && !f.prop && f.kind !== 'model' && (
          <div class="origin-chain" aria-label="设置来源">
            <span class={origin === '内置' ? 'current-source' : ''}>
              {tier ? tier + '预设' : '内置'} <b>{raw(standard, f)}</b>
              {origin === '内置' && <I n="ok" size={15} />}
            </span>
            <I n="right" size={13} />
            <span class={origin === '个人' ? 'from-me current-source' : ''}>
              个人{' '}
              <b>
                {targetValue('个人').present === true
                  ? raw(targetValue('个人').value, f)
                  : targetValue('个人').present === null
                  ? '待核实'
                  : '未设置'}
              </b>
              {origin === '个人' && <I n="ok" size={15} />}
            </span>
            {!p.isBase && !f.only && (
              <>
                <I n="right" size={13} />
                <span class={origin === '工程' ? 'from-repo current-source' : ''}>
                  工程 <b>{src === '工程' ? display(p, f) : src === '未核实' ? '待核实' : '继承'}</b>
                  {origin === '工程' && <I n="ok" size={15} />}
                </span>
              </>
            )}
          </div>
        )}
        {f.lock ? (
          <Note icon="lock">合入主分支必须确认。允许代合的工程也需要本次单独授权。</Note>
        ) : f.kind === 'texts' && !Array.isArray(original) ? (
          <Note tone="amber">未读取完整提示。请核对偏好文件原文。</Note>
        ) : !p.config.ok ? (
          <Note tone="amber">请先修复配置校验错误。快照中的值仅供核对。</Note>
        ) : (
          <>
            {f.prop && f.help && <p class="f13 sub">{f.help}</p>}
            {!oneLayer && (
              <div class="between wrap">
                <h3>调整范围</h3>
                <Segments
                  label="调整范围"
                  values={[
                    ['工程', '工程 · ' + uniqueRepo(a.data, p.id)],
                    ['个人', '我的个人默认'],
                  ]}
                  value={layer}
                  onChange={switchLayer}
                />
              </div>
            )}
            <div class="target-intent">
              <I n={layer === '工程' ? 'folder' : 'monitor'} size={17} />
              <ScopeSentence {...{ a, p, f, layer, edits, trial }} />
            </div>
            {hidden?.dirty && (
              <Note tone={hidden.err ? 'amber' : 'blue'}>
                {hidden.err ? '另一层有输入错误。' : '已包含另一层修改。'}{' '}
                <button class="link" onClick={() => switchLayer(other)}>
                  查看{srcLabel(other)}
                </button>
              </Note>
            )}
            {layer === '个人' && src === '工程' && !conflict && target.present !== false && (
              <small>
                {target.present ? '工程已固定同值，不跟随个人调整。' : '个人原值未采集，请先核对原文。'}
              </small>
            )}
            {remove ? (
              <Note>
                移除后
                {f.kind === 'model'
                  ? '将使用' +
                    roleSource(modelAfter(personalContext(a.data), roleKey(f), edits)).replace(
                      '沿用通用',
                      '通用阶段的候选'
                    )
                  : f.kind === 'track'
                  ? Object.keys(p.tracks).length === 1 ? '将自动选择唯一轨道' : '创建新路线时需指定轨道'
                  : layer === '工程'
                  ? '将沿用上层设置'
                  : '将恢复内置默认'}
                。
                {f.kind === 'model' && modelAfter(personalContext(a.data), roleKey(f), edits)?.count
                  ? namesFor(modelAfter(personalContext(a.data), roleKey(f), edits))
                  : ''}
              </Note>
            ) : (
              <>
                <div class="field">
                  {f.kind !== 'model' && <span>{tier ? '拟调整偏好 · 各档位共用' : '拟调整为'}</span>}
                  {f.kind === 'bool' ? (
                    <Segments
                      value={v}
                      onChange={change}
                      values={[
                        [true, '开启'],
                        [false, '关闭'],
                      ]}
                      label={f.label}
                    />
                  ) : Array.isArray(f.kind) ? (
                    <Segments
                      value={v}
                      onChange={change}
                      values={f.kind.map((t) => [t, raw(t, f)])}
                      label={f.label}
                    />
                  ) : f.kind === 'number' ? (
                    <div class="flex">
                      <input
                        data-first
                        type="number"
                        aria-label={f.label}
                        disabled={v === null}
                        step="1"
                        min={f.min}
                        max={f.max ?? undefined}
                        value={v ?? ''}
                        onInput={(e) => change(e.currentTarget.value)}
                      />
                      <span class="nwrap sub">{f.unit}</span>
                      {f.nullable && (
                        <button
                          class={'choice ' + (v === null ? 'chosen' : '')}
                          aria-pressed={v === null}
                          onClick={() => change(v === null ? target.value ?? '' : null)}
                        >
                          <I n={v === null ? 'ok' : 'dot'} size={15} />
                          {f.nil || '不限'}
                        </button>
                      )}
                    </div>
                  ) : f.kind === 'track' ? (
                    <ButtonSelect
                      value={v || ''}
                      label={f.label}
                      onChange={change}
                      options={[['', '请选择'], ...Object.keys(p.tracks).map((k) => [k, k])]}
                    />
                  ) : f.kind === 'texts' ? (
                    <TextListEditor value={v} change={change} />
                  ) : f.kind === 'model' ? (
                    <>
                      {v !== null && <CandidateEditor
                        value={v}
                        change={change}
                        models={personalContext(a.data).config.models}
                      />}
                      {!__REPLAY__ && (
                        <button class="link f13" onClick={() => change(v === null ? original?.candidates || [] : null)}>
                          {v === null ? '已显式留空 · 改为填写候选' : '显式留空（null）'}
                        </button>
                      )}
                    </>
                  ) : (
                    <input
                      data-first
                      aria-label={f.label}
                      value={v ?? ''}
                      onInput={(e) => change(e.currentTarget.value)}
                    />
                  )}
                  {!err && f.kind === 'number' && f.max && (
                    <small>
                      {f.min} – {f.max} {f.unit}
                    </small>
                  )}
                  {err && ((v !== undefined && f.kind !== 'model') || active.dirty || !active.file) && (
                    <div
                      role={f.kind === 'texts' ? 'status' : 'alert'}
                      class={f.kind === 'texts' ? 'sub f13' : 'tinted red f13'}
                    >
                      {err}
                    </div>
                  )}
                  {canFix && (
                    <div class="between wrap">
                      <small>
                        {explicit
                          ? layer === '工程'
                            ? '将固定此值，不再跟随个人偏好'
                            : '将固定此值，不再继承'
                          : '当前沿用上层'}
                      </small>
                      <button
                        class="link f13"
                        aria-pressed={explicit}
                        onClick={() => {
                          fixValue(!explicit)
                          warning(false)
                        }}
                      >
                        {explicit ? '取消固定' : '固定当前值'}
                      </button>
                    </div>
                  )}
                </div>
              </>
            )}
            {(!__REPLAY__ || layer !== '登记') && target.present === true && (
              <div>
                <button
                  class="link f13"
                  onClick={() => {
                    reset(!remove)
                    warning(false)
                  }}
                >
                  {remove ? '改为填写新值' : f.kind === 'track' ? '移除默认轨道' : f.prop ? '移除登记值，恢复关闭' : '移除该层设置，恢复继承'}
                </button>
              </div>
            )}
            <TrialStatus trial={trial} />
            {(__REPLAY__ || !f.prop) && (affectedEdits || f.key === 'models.stage') && !err && !hidden?.err && <Impact {...{ a, p, f, edits, tier, trial }} />}
            <div class="edit-file">
              <details>
                <summary>{srcLabel(layer)} · 文件与字段</summary>
                <code>{file}</code>
                <code>{f.prop ? 'repos_config.' + p.id + '.' + f.key : f.key}</code>
                {currentFile && currentFile !== file && (
                  <span>
                    当前来源　{srcLabel(src)} · {currentFile}
                  </span>
                )}
              </details>
            </div>
            {warn && <Note tone="amber">尚有修改未加入草稿，再次关闭将放弃本次编辑。</Note>}
          </>
        )}
      </div>
      <footer class="dialog-foot">
        {!f.lock && p.config.ok && <small>只预览，不写入文件</small>}
        <Button cl="ghost" onClick={() => (old && !pending.length ? a.modal('preview', { registration: f.prop ? p.id : '' }) : dismiss())}>
          {warn ? '放弃编辑' : old && !pending.length ? '返回预览' : '关闭'}
        </Button>
        {!f.lock && p.config.ok && (
          <Button cl="primary" disabled={!ready} onClick={save}>
            {pending.length === 1 && pending[0].revert
              ? '恢复原值'
              : pending.length > 1
              ? '预览两层变更'
              : '预览变更'}
          </Button>
        )}
      </footer>
    </Dialog>
  )
}
export function Preview({ a, close, registration = '' }) {
  const group = d => d.layer === '登记' ? d.id : ''
  const groups = [...new Set(Object.values(a.edits).map(group))]
  const [chosen, choose] = useState(registration)
  const selected = __REPLAY__ ? '' : groups.includes(chosen) ? chosen : groups[0] || ''
  const target = a.data.repos.find(r => r.id === selected)
  const drafts = listOf(a.edits).filter(([, d]) => __REPLAY__ || group(d) === selected).map(([k, d]) => {
    if (__REPLAY__) return [k, d]
    if (d.layer === '登记') {
      const field = configItems.find(item => item.key === d.key)
      return [k, { ...d, before: display(target, field) + ' · ' + source(target, field),
        file: a.data.registry.path, revision: a.data.registry.revision }]
    }
    const config = d.layer === '个人' ? a.data.personalConfig : a.data.repos.find(r => r.id === d.id)?.config
    const f = configItems.find(item => item.key === d.key)
    const before = !config?.ok ? '未核实' : d.kind === 'model' ? roleSource(config.models[roleKey(f)])
      : Object.hasOwn(config.declarations, d.key) ? raw(config.declarations[d.key], f) : '未设置'
    return [k, { ...d, before, file: config?.file.path, revision: config?.file.revision }]
  })
  const files = previewFiles(Object.fromEntries(drafts))
  const trial = useTrial(a.data, a.edits, selected)
  const drop = (k) => {
    const result = { ...a.edits }
    delete result[k]
    a.edit(result)
    if (!Object.keys(result).length) close()
  }
  const [mode, select] = useState('impact')
  const { save, panel } = useSave(a, trial, close, selected)
  if (panel) return panel
  const canApply = !__REPLAY__ && a.data.canApply && drafts.length > 0
  const repoFor = (d) => d.kind === 'model' ? settingsContext(a, models)
    : a.data.repos.find((r) => r.id === d.id) || personalContext(a.data)
  const problems = (d) =>
    !d.remove &&
    validate(
      configItems.find((f) => f.key === d.key),
      d.value,
      repoFor(d),
      a
    )
  const fields = Array.from(new Set(drafts.map(([, d]) => d.key)))
  return (
    <Dialog close={close} label="预览变更" cl="preview-modal">
      <DialogTitle label={'预览变更 · ' + drafts.length + ' 项'} close={close} />
      <div class="dialog-body stack g20">
        <div class="between wrap">
          <Segments
            label="预览内容"
            values={[
              ['impact', '影响与差异'],
              ['text', '配置片段'],
            ]}
            value={mode}
            onChange={select}
          />
          <Pill tone="muted" icon="file">
            {canApply ? '待确认 · ' + drafts.length + (selected ? ' 项登记' : ' 项偏好') : '未写入文件'}
          </Pill>
        </div>
        {!__REPLAY__ && groups.length > 1 && <div class="between wrap">
          <ButtonSelect label="本次保存范围" value={selected} onChange={choose}
            options={groups.map(id => [id, id ? '本机登记 · ' + id : '个人与工程偏好'])} />
          <small>分开确认，其他草稿保留</small>
        </div>}
        {target && <div class="stack g8">
          <b>{target.id} · {target.forge} · {target.host} · {target.owner || '账号未核实'}</b>
          <code>{displayPath(target.path, a)}</code>
          <Note tone="amber">仅改本机登记，不提交、推送或合并。保存不会新增、撤销或改写单次授权。后续代合仍须核对有效授权、目标快照和检查结果。</Note>
          {drafts.map(([, d]) => <small key={d.key}>{configItems.find(f => f.key === d.key).help}</small>)}
        </div>}
        <TrialStatus trial={trial} />
        {mode === 'impact' ? (
          <>
            {fields.map((key) => {
              const changes = drafts.filter(([, d]) => d.key === key)
              const f = configItems.find((f) => f.key === key)
              const p = repoFor(changes[0][1])
              return (
                <section key={key} class="stack g12 preview-item">
                  <div class="between wrap">
                    <h3>{f.label}</h3>
                    <code>{f.key}</code>
                  </div>
                  {changes.map(([k, d]) => (
                    <div key={k} class="preview-line">
                      <div class="between wrap">
                        <div class="line g8">
                          <I n={d.layer === '工程' ? 'folder' : 'monitor'} />
                          <b>
                            {d.layer === '个人'
                              ? '我的个人默认'
                              : uniqueRepo(a.data, d.id) + ' · ' + srcLabel(d.layer)}
                          </b>
                        </div>
                        <div class="line">
                          <IconButton
                            label={'更改 ' + d.layer + ' ' + d.label}
                            icon="edit"
                            onClick={() => cardEdit(a, repoFor(d), f, d.layer, d.tier)}
                          />
                          <IconButton
                            icon="x"
                            label={'移除 ' + d.layer + ' ' + d.label}
                            onClick={() => drop(k)}
                          />
                        </div>
                      </div>
                      <small>{displayPath(d.file, a)}
                        {canApply && <span title={d.revision}>
                          {' · ' + (d.revision ? '版本 ' + d.revision.slice(0, 12) : '尚未创建')}
                        </span>}
                      </small>
                      {d.kind !== 'model' && (
                        <div class="line g8 wrap value-diff">
                          <span class="sub">{d.before}</span>
                          <I n="arrow" size={15} />
                          <b class="tinted blue">{d.after}</b>
                          {trial?.impact && <span>生效为 {trial.impact[key].after === null ? '' : raw(trial.impact[key].after, f) + ' · '}{trial.impact[key].origin}</span>}
                        </div>
                      )}
                      {d.kind === 'model' && (d.remove || d.value === null) && (
                        <span class="sub">{d.remove ? '移除单独设置' : '显式留空（null）'}</span>
                      )}
                      {problems(d) && <Note tone="red">{problems(d)}</Note>}
                    </div>
                  ))}
                  {!selected && <Impact a={a} p={p} f={f} trial={f.prop ? null : trial} expanded />}
                </section>
              )
            })}
            {(drafts.some(([, d]) => d.layer === '工程') ||
              fields.some((k) => configItems.find((f) => f.key === k)?.tab === flow)) && (
              <div class="draft-impact-note">
                {fields.some((k) => configItems.find((f) => f.key === k)?.tab === flow) && (
                  <span>
                    <I n="branch" size={15} />
                    流程调整仅用于新路线
                  </span>
                )}
                {drafts.some(([, d]) => d.layer === '工程') && (
                  <span>
                    <I n="folder" size={15} />
                    共享工程文件后，采用该文件的成员也会受影响
                  </span>
                )}
              </div>
            )}
          </>
        ) : (
          <>
            {files.map(({ file, removals, updates }) => (
              <section class="stack g12" key={file}>
                <code>{displayPath(file, a)}</code>
                {removals.length > 0 && (
                  <Note tone="amber">需移除的字段　{removals.join('、')}。请同时核对是否留下空分组。</Note>
                )}
                {!!updates.length && !trial?.error && !trial?.pending &&
                  (updates.some(problems) ? (
                    <Note tone="red">请先修正「影响与差异」中的输入错误。</Note>
                  ) : (
                    <Code caption="仅合并下列字段，保留其他配置" text={serial(
                      updates.map(d => d.value === null ? { ...d, kind: 'null' } : d)
                    )} />
                  ))}
              </section>
            ))}
            <div class="stack g8">
              <Code caption="各工程主检出 · 配置校验" text="loop config check --repo-dir . --json" />
              <small>校验后重新读取本机配置。</small>
            </div>
          </>
        )}
      </div>
      <footer class="dialog-foot">
        <Button cl={canApply ? 'ghost' : 'primary'} onClick={close}>保留草稿</Button>
        {canApply && (trial?.error
          ? <Button cl="primary" disabled={a.busy} onClick={a.refreshConfig}>刷新并重新试算</Button>
          : <Button cl="primary" disabled={a.busy || !trial?.token || drafts.some(([, d]) => problems(d))}
              onClick={save}>{selected ? '确认保存本机登记' : '确认并保存'}</Button>)}
      </footer>
    </Dialog>
  )
}

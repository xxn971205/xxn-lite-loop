import {
  h,
  Fragment,
  I,
  Button,
  ButtonSelect,
  IconButton,
  Dialog,
  DialogTitle,
  ProjectMark,
  Segments,
  TabStrip,
  Pill,
  Empty,
  Note,
  Code,
  Row,
  useRef,
  useState,
  usePageValue,
  useLayoutEffect,
  useEffect,
  moveRow,
} from './ui.jsx'
import { later, uniqueRepo, short, includes, titleFor, findIssue, displayPath } from '../prototype/model.js'
import {
  reviewTabs,
  reportScope,
  retroFiles,
  ideaKey,
  historyView,
  noteDimensions,
  noteStates,
  lookupRef,
  notesIn,
  reportsIn,
  allIdeas,
  reviewSummary,
  reviewBreakdown,
  issueReview,
  reviewOf,
  plainTitle,
  shortRef,
  reportsFor,
  reviewOutline,
  draftFor,
} from './retrospective.js'
import { Reader, CopyText } from './reader.jsx'
import { lineTime, hasText } from './reading.js'
import { MetricRows, ScopeCode } from './ops.jsx'

function Ref({ a, link, tab, label }) {
  const i = lookupRef(a.data, link)
  return i ? (
    <button class="ref-link" title={i.title} onClick={() => a.open(i, tab)}>
      {label || uniqueRepo(a.data, i.repo) + ' #' + i.number}
      <I n="upRight" size={14} />
    </button>
  ) : (
    <span class="sub f13">{link} · 未查到</span>
  )
}
function AuditField({ label, children }) {
  return (
    <section class="review-field">
      <h3>{label}</h3>
      {typeof children === 'string' ? <p>{children}</p> : children}
    </section>
  )
}
const tabLink = (a, tab, extra = {}) => a.go('retro', { tab, ...extra })
function OverviewTiles({ a, summary }) {
  const { total, affected } = summary
  const notes = notesIn(a),
    ideas = allIdeas(a),
    reports = reportsIn(a)
  const known = ideas.filter((i) => i.progress === '已验证').length
  return (
    <div class="review-metrics box">
      <div class="review-kpi">
        <span>盘点候选{total != null ? ' · ' + affected + ' 个工程' : ''}</span>
        <b>{total ?? '—'}</b>
        <small>{reviewBreakdown(summary)}</small>
      </div>
      <button class="review-kpi" onClick={() => tabLink(a, '摩擦记录')}>
        <span>
          {a.scope === '*' ? '全部摩擦' : '关联摩擦'}
          <I n="right" size={15} />
        </span>
        <b>{notes.available || notes.scoped.length ? notes.scoped.length : '—'}</b>
        <small>
          {notes.available
            ? a.scope === '*'
              ? notes.unbound + ' 条未绑定' + (a.notes?.length ? ' · 含本窗口草稿' : '')
              : `全部工程共 ${notes.all.length} 条`
            : '未采集本机便签'}
        </small>
      </button>
      <button class="review-kpi" onClick={() => tabLink(a, '改进跟踪')}>
        <span>
          {a.scope === '*' ? '报告中的建议' : '关联报告全部建议'}
          <I n="right" size={15} />
        </span>
        <b>{reports.length ? ideas.length : '—'}</b>
        <small>
          {reports.length
            ? `来自 ${reports.length} 份报告 · ${known ? known + ' 项有验证记录' : '验证结果待核实'}`
            : '本次未查到关联报告'}
        </small>
      </button>
    </div>
  )
}
function WatermarkHelp({ a }) {
  return (
    <details class="review-disclosure">
      <summary>
        水位怎么算？
        <I n="down" size={14} />
      </summary>
      <p>
        Loop
        在本机为每个工程保留上次盘点的上限，以及当时还在途的较小编号。跨需求盘点只取实际结单，编号空缺不计数。
      </p>
      <p>
        例如上次盘到 #80，保留了当时在途的 #76。后来 #76 和 #85 结单，本轮就增加 2
        条。没有水位的工程，先列出首次盘点候选。
      </p>
      <p>水位只表示盘点边界。单项复盘结果、建议是否落实，要分别查看证据。</p>
      {retroFiles(a.data)?.waterPath && <code>{displayPath(retroFiles(a.data).waterPath, a)}</code>}
    </details>
  )
}
function Intake({ a }) {
  const summary = reviewSummary(a.data, a.view.repos),
    { rows, total } = summary
  const [selected, pick] = usePageValue(a, 'water-id', a.opts.water || rows[0]?.repo.id)
  const [q, search] = usePageValue(a, 'water-q', '')
  const [view, mode] = usePageValue(a, 'water-filter', '增量')
  const current = rows.find((r) => r.repo.id === selected) || rows[0]
  const list = current
    ? (view === '增量' && !current.reason ? current.selected : current.ended).filter((i) => findIssue(i, q))
    : []
  const [showList, toggleList] = useState(false)
  const switchTo = (row) => {
    pick(row.repo.id)
    search('')
    mode('增量')
  }
  if (!current) return <Empty title="当前范围没有已登记工程" />
  const mark = current.at
  return (
    <div class="stack g20">
      <OverviewTiles {...{ a, summary }} />
      <div class="between wrap">
        <h2>跨需求盘点</h2>
        <div class="wrap g8">
          <button class="link f13" onClick={() => tabLink(a, '复盘报告')}>
            查看复盘报告
            <I n="right" size={14} />
          </button>
          <Button icon="list" cl="outline" disabled={total == null} onClick={() => toggleList(true)}>
            整理盘点清单
          </Button>
        </div>
      </div>
      <div class="review-workspace water-desk">
        <div class="stack g12">
          <div class="box water-table" onKeyDown={(e) => moveRow(e, 'button', true)}>
            <div class="water-row heads">
              <span>工程</span>
              <span>上次水位</span>
              <span>待盘点</span>
            </div>
            {rows.map((r) => (
              <button
                key={r.repo.id}
                class="water-row"
                aria-pressed={current === r}
                onClick={() => switchTo(r)}
              >
                <span class="water-project">
                  <ProjectMark id={r.repo.id} size={24} />
                  <span class="stack g4">
                    <b class="clip" title={r.repo.id}>
                      {uniqueRepo(a.data, r.repo.id)}
                    </b>
                    <small>{r.label}</small>
                  </span>
                </span>
                <span class="stack g4">
                  {r.at ? (
                    <>
                      <b>#{r.high}</b>
                      <small>{lineTime(r.at.at)}</small>
                    </>
                  ) : (
                    <small>{r.known ? '未设水位' : '未核实'}</small>
                  )}
                </span>
                <span class="water-count">
                  <b>{r.quantity ?? '—'}</b>
                  <I n="right" size={15} />
                </span>
              </button>
            ))}
          </div>
          <WatermarkHelp a={a} />
        </div>
        <section class="box review-detail water-focus" key={current.repo.id}>
          <div class="between wrap">
            <div class="line g8">
              <ProjectMark id={current.repo.id} size={24} />
              <h3>{uniqueRepo(a.data, current.repo.id)}</h3>
            </div>
            {current.reason && current.ended.length ? (
              <span class="sub f13">已读结单 {current.ended.length}</span>
            ) : !current.reason ? (
              <Segments
                label="工程结单筛选"
                value={view}
                onChange={mode}
                values={[
                  ['增量', '待盘点 ' + current.quantity],
                  ['全部', '全部结单 ' + current.ended.length],
                ]}
              />
            ) : null}
          </div>
          {current.reason && current.unknown.length > 0 && (
            <Note tone="amber">上次保留的 {current.unknown.map(n => '#' + n).join('、')} 本次未查到</Note>
          )}
          {current.reason && !current.ended.length ? (
            <Empty icon="cloud" title={current.reason}>
              <Button cl="outline" onClick={() => a.modal('data')}>
                查看快照范围
              </Button>
            </Empty>
          ) : (
            <>
              {current.reason ? (
                <button class="link f13" onClick={() => a.modal('data')}>
                  {current.reason} · 待盘点数未核实 <I n="right" size={14} />
                </button>
              ) : null}
              {!current.reason && current.outstanding.length > 0 && (
                <p class="f13">保留在途　{current.outstanding.map((n) => '#' + n).join('、')}</p>
              )}
              {!current.reason && current.unknown.length > 0 && (
                <Note tone="amber">
                  上次保留的 {current.unknown.map((n) => '#' + n).join('、')} 本次未查到
                </Note>
              )}
              {(current.ended.length > 6 || q) && (
                <label class="inputWithI">
                  <I n="search" size={15} />
                  <input
                    type="search"
                    aria-label="筛选盘点需求"
                    placeholder="按标题或编号查找"
                    value={q}
                    onInput={(e) => search(e.target.value)}
                  />
                </label>
              )}
              {list.length ? (
                <div class="ended-list">
                  {list.map((i) => (
                    <button key={i.issue} onClick={() => a.open(i, 'summary')}>
                      <span class="stack g4 grow">
                        <b>{i.title}</b>
                        <small>
                          #{i.number}　{i.closed?.result || '已结束'} · {issueReview(a.data, i)}
                        </small>
                      </span>
                      {!current.reason && (
                        <Pill
                          tone={
                            current.late.includes(i)
                              ? 'amber'
                              : !current.selected.includes(i)
                              ? 'muted'
                              : 'blue'
                          }
                        >
                          {current.late.includes(i)
                            ? '低号补结'
                            : !current.selected.includes(i)
                            ? '水位内'
                            : current.at
                            ? '新增'
                            : '首次'}
                        </Pill>
                      )}
                      <I n="right" size={14} />
                    </button>
                  ))}
                </div>
              ) : (
                <Empty
                  icon={q ? 'search' : current.unknown.length ? 'cloud' : 'ok'}
                  title={
                    q
                      ? '没有匹配的记录'
                      : current.unknown.length
                      ? '低号待核对'
                      : current.ended.length
                      ? '未发现新增结单'
                      : '暂无已结束需求'
                  }
                >
                  {q && <Button onClick={() => search('')}>清除筛选</Button>}
                </Empty>
              )}
              {current.quantity > 0 && (
                <div class="review-footer">
                  <span>
                    {current.unknown.length
                      ? '上次保留项待核实'
                      : current.at && current.high === current.proposal && current.late.length > 0
                      ? (current.late.length === 1
                          ? '补盘 #' + current.late[0].number
                          : '补盘 ' + current.late.length + ' 条') +
                        '，水位仍为 #' +
                        current.high
                      : '盘点后水位 #' + current.proposal}
                    {current.leave.length > 0
                      ? ' · 需保留 ' + current.leave.map((n) => '#' + n).join('、')
                      : ''}
                  </span>
                  <button
                    class="link"
                    onClick={() => tabLink(a, '交付记录', { target: current.selected[0].issue })}
                  >
                    核对交付证据
                    <I n="right" size={13} />
                  </button>
                </div>
              )}
            </>
          )}
        </section>
      </div>
      {showList && (
        <Dialog label="跨需求盘点清单" cl="preview-modal" close={() => toggleList(false)}>
          <DialogTitle label="跨需求盘点清单" close={() => toggleList(false)} />
          <div class="dialog-body">
            <Code caption="仅供核对 · 不推进水位" text={reviewOutline(a, summary)} />
          </div>
        </Dialog>
      )}
    </div>
  )
}
function Filter({ value, onChange, label, placeholder = label }) {
  return (
    <label class="inputWithI">
      <I n="search" size={15} />
      <input
        type="search"
        aria-label={label}
        placeholder={placeholder}
        value={value}
        onInput={(e) => onChange(e.target.value)}
      />
    </label>
  )
}
function FullFile({ a, file, close, label, initial }) {
  return (
    <Dialog label={label} cl="review-file" close={close}>
      <DialogTitle label={label} close={close} />
      <div class="dialog-body stack g12">
        <code>{displayPath(file.path, a)}</code>
        <Reader text={file.text} initial={initial} label={label} />
      </div>
    </Dialog>
  )
}
export function NoteDraft({ a, row, save, close }) {
  const single = a.scope.startsWith('r:') ? a.scope.slice(2) : ''
  const originalRef = row?.refs?.[0] || ''
  const originalRepo = row?.repo || (row ? '' : single)
  const originalKind = originalRef ? 'issue' : originalRepo ? 'repo' : 'all'
  const [text, setText] = useState(row?.text || ''),
    [dim, assign] = useState(row?.dimension || noteDimensions[1]),
    [warn, ask] = useState(false)
  const [scope, select] = useState(originalKind),
    [ref, link] = useState(originalRef)
  const [repo, choose] = useState(originalRepo || single),
    [query, find] = useState('')
  const changed =
    text !== (row?.text || '') ||
    dim !== (row?.dimension || noteDimensions[1]) ||
    scope !== originalKind ||
    (scope === 'issue' && ref !== originalRef) ||
    (scope === 'repo' && repo !== originalRepo)
  const cancel = () => {
    if (changed && !warn) {
      ask(true)
      return
    }
    close()
  }
  const issues = a.view.issues.filter((i) => !query.trim() || findIssue(i, query))
  const selected = scope === 'issue' ? ref : ''
  const owner = selected ? selected.slice(0, selected.lastIndexOf('#')) : scope === 'repo' ? repo : ''
  const valid =
    !!text.trim() && (scope === 'all' || (scope === 'repo' && !!repo) || (scope === 'issue' && !!ref))
  function store() {
    if (!valid) return
    const item = {
      ...row,
      id: row?.id || 'draft-' + Date.now(),
      draft: true,
      state: row?.state || '待梳理',
      text: text.trim(),
      raw: text.trim(),
      dimension: dim,
      refs: selected ? [selected] : [],
      repo: owner || null,
      date: '本次草稿',
    }
    if (save) return save(item)
    a.setNotes([item, ...a.notes])
    a.choose(owner ? a.scope : '*', 'retro', { tab: '摩擦记录', note: item.id })
    a.notify('已保存摩擦草稿 · 仅当前窗口可见')
  }
  const selectedTitle = a.view.issues.find((i) => i.issue === ref)
  return (
    <Dialog label="记录摩擦" cl="edit-modal" close={cancel}>
      <DialogTitle label={row ? '编辑摩擦草稿' : '记录摩擦'} close={cancel} />
      <div class="dialog-body stack">
        <label class="field">
          观察与建议
          <textarea
            data-first
            rows="5"
            aria-label="观察与建议"
            placeholder="当时在做什么，哪里不顺？可以留下复现条件和你期待的结果。"
            value={text}
            onInput={(e) => {
              setText(e.target.value)
              ask(false)
            }}
          />
        </label>
        <div class="between wrap">
          <h3>发生在哪一环</h3>
          <ButtonSelect
            label="便签分类"
            value={dim}
            options={noteDimensions.map((t) => [t, t])}
            onChange={assign}
          />
        </div>
        <div class="between wrap">
          <h3>记录归属</h3>
          <Segments
            label="记录归属"
            value={scope}
            onChange={(v) => {
              select(v)
              ask(false)
            }}
            values={[
              ['all', '全局'],
              ['repo', '工程'],
              ['issue', '需求'],
            ]}
          />
        </div>
        {scope === 'all' ? (
          <small>全局记录 · 未绑定工程</small>
        ) : scope === 'repo' ? (
          <ButtonSelect
            label="关联工程"
            value={repo}
            options={[['', '选择工程'], ...a.view.repos.map((p) => [p.id, uniqueRepo(a.data, p.id)])]}
            onChange={(v) => {
              choose(v)
              ask(false)
            }}
          />
        ) : (
          <div class="stack g8">
            {a.view.issues.length > 10 && (
              <Filter
                label="筛选关联需求"
                placeholder="搜索工程、标题或编号"
                value={query}
                onChange={(v) => {
                  find(v)
                  link('')
                }}
              />
            )}
            {issues.length ? (
              <ButtonSelect
                label="关联需求"
                value={ref}
                onChange={(v) => {
                  link(v)
                  ask(false)
                }}
                options={[
                  ['', '选择需求 · ' + issues.length + ' 条'],
                  ...issues.map((i) => [i.issue, titleFor(i) + ' · ' + i.title]),
                ]}
              />
            ) : (
              <small>当前列表没有匹配的需求。</small>
            )}
            {selectedTitle && (
              <small>
                {selectedTitle.repo}　#{selectedTitle.number}
              </small>
            )}
          </div>
        )}
        {warn && <Note tone="amber">再次关闭会放弃本次编辑。</Note>}
      </div>
      <div class="dialog-foot">
        <small>仅保留在本窗口</small>
        <Button cl="ghost" onClick={cancel}>
          {warn ? '放弃编辑' : '取消'}
        </Button>
        <Button cl="primary" disabled={!valid} onClick={store}>
          保存草稿
        </Button>
      </div>
    </Dialog>
  )
}

function DraftAction({ a, source, item }) {
  const seed = draftFor(source, item, a.data.repos)
  const existing = a.drafts.find((d) => d.from === seed.from)
  if (!existing && source === 'note' && item.state !== '拟转单') return null
  return (
    <div class="line wrap g8">
      <Button icon="edit" cl="outline sm" onClick={() => a.modal('new', { i: existing, seed })}>
        {existing ? '查看关联草稿' : '起草改进需求'}
      </Button>
      {existing && <small>{uniqueRepo(a.data, existing.repo)} · 未建单</small>}
    </div>
  )
}
function Friction({ a }) {
  const { all, scoped, available, unbound } = notesIn(a),
    file = retroFiles(a.data)?.notes?.file
  const [q, search] = usePageValue(a, 'note-search', a.opts.search || '')
  const [dim, filter] = usePageValue(a, 'note-dim', '全部'),
    [flag, mark] = usePageValue(a, 'note-flag', '全部')
  const [ref, pick] = usePageValue(a, 'note-ref', a.opts.note)
  const [onlyGlobal, toggleGlobal] = usePageValue(a, 'note-global', false)
  const localFilter = onlyGlobal && a.scope === '*' && unbound > 0
  const [raw, original] = usePageValue(a, 'note-mode', false)
  const [editor, edit] = useState(null),
    [source, inspect] = useState(false)
  const [removing, remove] = useState(null)
  const options = [
    '全部',
    ...noteDimensions,
    ...(scoped.some((n) => !noteDimensions.includes(n.dimension)) ? ['未分类'] : []),
  ]
  const rows = scoped.filter(
    (n) =>
      (!localFilter || (!n.repo && !n.refs?.length)) &&
      (flag === '全部' || flag === n.state) &&
      (dim === '全部' || (noteDimensions.includes(n.dimension) ? n.dimension : '未分类') === dim) &&
      (/#\d+$/.test(q.trim())
        ? n.refs?.some(
            (link) =>
              link.toLowerCase() === q.trim().toLowerCase() ||
              (q.trim().startsWith('#') && link.endsWith(q.trim()))
          )
        : includes([n.id, n.refs?.join(' '), n.text, n.raw, n.dimension, n.stage, n.repo].join(' '), q))
  )
  const chosen = rows.find((n) => n.id === ref) || rows[0]
  const unfiltered = () => {
    toggleGlobal(false)
    filter('全部')
    mark('全部')
    search('')
  }
  const change = (item) => {
    a.setNotes([item, ...a.notes.filter((n) => n.id !== item.id)])
    unfiltered()
    pick(item.id)
    edit(null)
    original(false)
    if (!item.patch && a.scope !== '*' && !item.refs?.length && !item.repo)
      a.choose('*', 'retro', { tab: '摩擦记录', note: item.id })
  }
  const setStatus = (state) => {
    if (chosen.draft) change({ ...chosen, state })
    else if (state === '待梳理') a.setNotes(a.notes.filter((n) => n.id !== chosen.id))
    else change({ id: chosen.id, patch: true, state })
  }
  const idea = chosen && allIdeas(a).find((i) => i.note === chosen.id)
  const stateLabel = (n) => (n.state || '待梳理') + (n.draft || n.changed ? ' · 草稿' : '')
  return (
    <div class="stack g12">
      <div class="between wrap">
        <div class="wrap g12">
          <h2>
            {a.scope === '*' ? '全部摩擦' : '当前范围的摩擦'}
            {available || scoped.length ? ' · ' + scoped.length : ''}
          </h2>
          {a.scope === '*' ? (
            unbound > 0 && (
              <button
                class={'choice ' + (localFilter ? 'chosen' : '')}
                aria-pressed={localFilter}
                onClick={() => toggleGlobal(!localFilter)}
              >
                未绑定工程 {unbound}
              </button>
            )
          ) : (
            <button class="link f13" onClick={() => a.choose('*', 'retro', { tab: '摩擦记录' })}>
              查看全部工程{all.length ? ' · ' + all.length + ' 条' : ''}
            </button>
          )}
        </div>
        <div class="wrap g8">
          {a.scope === '*' && hasText(file) && (
            <Button cl="ghost" icon="file" onClick={() => inspect(true)}>
              全局便签原文
            </Button>
          )}
        </div>
      </div>
      {file?.state === '不可读' && <Note tone="amber">本机便签不可读，记录数量未知。</Note>}
      <div class="wrap review-filter">
        <Filter label="查找摩擦" placeholder="查现象、环节、编号或工程" value={q} onChange={search} />
        <ButtonSelect
          label="摩擦类别"
          value={dim}
          onChange={filter}
          options={options.map((t) => [t, t === '全部' ? '全部类别' : t])}
        />
        <ButtonSelect
          label="处理意向筛选"
          value={flag}
          onChange={mark}
          options={['全部', ...noteStates].map((t) => [t, t === '全部' ? '全部意向' : t])}
        />
        {(q || flag !== '全部' || dim !== '全部' || localFilter) && (
          <small role="status">{rows.length} 条匹配</small>
        )}
      </div>
      {!chosen ? (
        <Empty
          icon="note"
          title={
            file?.state === '不可读' ? '请核对便签文件和读取权限' :
            file?.state === '不存在' ? '本机便签文件不存在' :
            file?.state === '空文件' ? '本机便签为空文件' :
            !available && !scoped.length
              ? '本次没有采集便签正文'
              : !scoped.length
              ? '当前范围未发现便签'
              : '无匹配记录'
          }
        >
          {scoped.length ? (
            <Button onClick={unfiltered}>清除筛选</Button>
          ) : a.scope !== '*' ? (
            <Button onClick={() => a.choose('*', 'retro', { tab: '摩擦记录' })}>查看全部工程</Button>
          ) : (
            <Button onClick={() => a.modal('data')}>查看采集说明</Button>
          )}
        </Empty>
      ) : (
        <div class="review-workspace">
          <SelectionList caption="摩擦记录" now={chosen.id}>
            {rows.map((n) => (
              <button key={n.id} data-id={n.id} aria-pressed={chosen.id === n.id} onClick={() => pick(n.id)}>
                <span class="between wrap">
                  <small>{n.dimension || '未分类'}</small>
                  <span class="sub f12">{n.date || '日期未记录'}</span>
                </span>
                <b>{plainTitle(n.text || n.raw, 53)}</b>
                <span class="between">
                  <small class="clip">
                    {n.refs?.length ? n.refs.map(shortRef).join('、') : n.repo ? short(n.repo) : '全局观察'}
                  </small>
                  <small>{stateLabel(n)}</small>
                </span>
              </button>
            ))}
          </SelectionList>
          <section class="box review-detail" key={chosen.id}>
            <div class="between wrap">
              <div class="line g8">
                <h3>摩擦详情</h3>
                <Pill tone="violet">{chosen.dimension || '未分类'}</Pill>
              </div>
              <Segments
                label="摩擦内容"
                values={[
                  [false, '正文'],
                  [true, '原记录'],
                ]}
                value={raw}
                onChange={original}
              />
            </div>
            <div class="wrap g12 sub f13">
              <span>{chosen.date}</span>
              {chosen.stage && <span>{chosen.stage}</span>}
              {!!chosen.refs?.length ? (
                chosen.refs.map((link) => <Ref key={link} {...{ a, link }} />)
              ) : (
                <span>{chosen.repo ? short(chosen.repo) : '未绑定工程'}</span>
              )}
              {chosen.count > 1 && <span>合并 {chosen.count} 条</span>}
            </div>
            {raw ? (
              <Code
                text={chosen.raw || chosen.text}
                caption={chosen.draft ? '本窗口草稿' : '本机便签原记录'}
              />
            ) : (
              <div class="note-original">{chosen.text || chosen.raw}</div>
            )}
            {idea && (
              <AuditField label="关联改进">
                <button class="link align-text" onClick={() => tabLink(a, '改进跟踪', { idea: idea.key })}>
                  {idea.title} · {idea.progress}
                  <I n="right" size={14} />
                </button>
              </AuditField>
            )}
            <div class="note-route">
              <div class="between wrap">
                <b>
                  处理意向　<small>仅本窗口</small>
                </b>
                <ButtonSelect
                  value={chosen.state}
                  label="标记便签"
                  options={noteStates.map((t) => [t, t])}
                  onChange={setStatus}
                />
              </div>
            </div>
            <DraftAction a={a} source="note" item={chosen} />
            <div class="review-footer">
              <CopyText text={chosen.text || chosen.raw} label="复制内容" />
              {chosen.draft ? (
                <div class="line">
                  <Button cl="ghost sm" icon="edit" onClick={() => edit(chosen)}>
                    编辑草稿
                  </Button>
                  {removing === chosen.id ? (
                    <>
                      <Button
                        cl="danger sm"
                        onClick={() => {
                          remove(null)
                          a.setNotes(a.notes.filter((n) => n.id !== chosen.id))
                        }}
                      >
                        确认删除
                      </Button>
                      <Button cl="ghost sm" onClick={() => remove(null)}>
                        取消
                      </Button>
                    </>
                  ) : (
                    <IconButton label="删除此草稿" icon="trash" onClick={() => remove(chosen.id)} />
                  )}
                </div>
              ) : (
                <span>
                  {chosen.changed ? '有意向草稿' : '本机便签'} · {chosen.id}
                </span>
              )}
            </div>
          </section>
        </div>
      )}
      {editor && <NoteDraft a={a} row={editor.id ? editor : null} save={change} close={() => edit(null)} />}
      {source && a.scope === '*' && hasText(file) && <FullFile a={a} file={file} close={() => inspect(false)} label="全部工程 · 便签原文" />}
    </div>
  )
}
function SelectionList({ caption, children, now }) {
  const ref = useRef(null)
  useLayoutEffect(() => {
    const root = ref.current,
      focus = root.querySelector('[aria-pressed="true"]')
    if (!focus) return
    const top = focus.offsetTop,
      bottom = top + focus.offsetHeight
    if (top < root.scrollTop) root.scrollTop = top
    if (bottom > root.scrollTop + root.clientHeight) root.scrollTop = bottom - root.clientHeight
  }, [now])
  return (
    <div
      aria-label={caption}
      class="review-select box"
      ref={ref}
      onKeyDown={(e) => moveRow(e, 'button', true)}
    >
      {children}
    </div>
  )
}
function reportSkips(data) {
  const stats = retroFiles(data)?.reportInventory
  if (!stats) return ''
  return [
    ['未识别', stats.unparsed],
    ['未匹配工程', stats.unmatched],
    ['空文件', stats.empty],
    ['读取失败', stats.unreadable],
    ['跳过', stats.skipped],
  ]
    .filter(([, n]) => n > 0)
    .map(([label, n]) => label + ' ' + n + ' 份')
    .join(' · ')
}
const emptyReport = (a, suggestions = false) => {
  const all = retroFiles(a.data)?.reports,
    matching = reportsIn(a).length
  const omitted = reportSkips(a.data)
  const title =
    suggestions && matching
      ? '已读 ' + matching + ' 份报告，未列出建议'
      : all?.length
      ? '本范围无关联报告'
      : !all
      ? '复盘报告未采集'
      : omitted
      ? '未读到可用报告'
      : '本机未找到复盘报告'
  return (
    <Empty icon="book" title={title} desc={!all?.length && omitted ? omitted : undefined}>
      {suggestions && matching ? (
        <Button onClick={() => tabLink(a, '复盘报告')}>阅读报告</Button>
      ) : a.scope !== '*' && all?.length ? (
        <Button onClick={() => a.choose('*', 'retro', { tab: '复盘报告' })}>查看全部工程</Button>
      ) : !all ? (
        <Button onClick={() => a.modal('data')}>采集方式</Button>
      ) : (
        <Button cl="outline" onClick={() => tabLink(a, '待盘点')}>
          待盘点
        </Button>
      )}
    </Empty>
  )
}
function SourceIssues({ a, report }) {
  const [show, expand] = useState(false)
  const { here, other } = reportScope(a, report)
  const visible = show ? [...here, ...other] : here.slice(0, 3)
  return (
    <div class="source-issues">
      <div class="between wrap">
        <b>来源需求</b>
        {report.refs.length > Math.min(3, here.length) && (
          <button class="disclose" aria-expanded={show} onClick={() => expand(!show)}>
            {show ? '收起' : '全部 ' + report.refs.length + ' 条'} <I n={show ? 'up' : 'down'} size={14} />
          </button>
        )}
      </div>
      {visible.map((link) => {
        const i = lookupRef(a.data, link)
        return (
          <div class="report-source-row" key={link}>
            {i && <ProjectMark id={i.repo} size={19} />}
            <Ref
              {...{ a, link }}
              label={i ? uniqueRepo(a.data, i.repo) + ' #' + i.number + '　' + i.title : undefined}
            />
            {other.includes(link) && <small>其他工程</small>}
          </div>
        )
      })}
    </div>
  )
}
function Reports({ a }) {
  const reports = reportsIn(a)
  const [selected, pick] = usePageValue(a, 'report', a.opts.plan || reports[0]?.plan)
  const report = reports.find((r) => r.plan === selected) || reports[0]
  const [isText, choose] = usePageValue(a, 'report-mode', a.opts.raw || false)
  if (!report) return emptyReport(a)
  const key = 'report-' + report.plan
  const { here, other } = reportScope(a, report)
  const skipped = reportSkips(a.data)
  const items = allIdeas(a).filter((i) => i.report === report)
  return (
    <div class="stack g12">
      <div class="between wrap">
        {reports.length > 1 ? (
          <ButtonSelect
            label="复盘报告"
            value={report.plan}
            onChange={pick}
            options={reports.map((r) => [r.plan, r.title])}
          />
        ) : (
          <h2 class="report-name">{report.title}</h2>
        )}
        <Segments
          label="复盘内容"
          value={isText}
          values={[
            [false, '关键结论'],
            [true, '报告全文'],
          ]}
          onChange={choose}
        />
      </div>
      <div class="between wrap review-metadata">
        <small>
          {other.length
            ? '本范围 ' + here.length + ' / ' + report.refs.length + ' 条来源 · 全报告 '
            : report.refs.length + ' 条来源需求 · '}
          {report.items.length} 项建议{skipped ? '　·　' + skipped : ''}
        </small>
        {!!report.items.length && (
          <button class="link f13" onClick={() => tabLink(a, '改进跟踪', { plan: report.plan })}>
            追踪建议
            <I n="arrow" size={14} />
          </button>
        )}
      </div>
      {isText ? (
        <>
          <code>{displayPath(report.file.path, a)}</code>
          <Reader
            text={report.file.text}
            key={key}
            label="复盘报告"
            memory={a.values}
            stateKey={key}
            initial={a.opts.readTerm}
          />
        </>
      ) : (
        <div class="review-workspace report-view">
          <section class="box review-detail">
            {report.problem && <AuditField label="主要问题">{report.problem}</AuditField>}
            <SourceIssues key={key} a={a} report={report} />
            {report.experiment?.metric && (
              <AuditField label="观察指标">{report.experiment.metric}</AuditField>
            )}
            {report.experiment?.baseline_anchor && (
              <AuditField label="对照基线">{report.experiment.baseline_anchor}</AuditField>
            )}
            {report.experiment?.success_criteria && (
              <AuditField label="验证标准">{report.experiment.success_criteria}</AuditField>
            )}
            {report.experiment?.rollback_criteria && (
              <AuditField label="停止或回退条件">{report.experiment.rollback_criteria}</AuditField>
            )}
          </section>
          <section class="box review-detail report-proposals">
            <div class="between">
              <h3>改进建议</h3>
            </div>
            {report.items.map((item) => {
              const id = ideaKey(report, item),
                entry = items.find((x) => x.key === id)
              return (
                <button class="proposal" key={id} onClick={() => tabLink(a, '改进跟踪', { idea: id })}>
                  <span class="stack g8 grow">
                    <span class="line g8 wrap">
                      <small>
                        {item.id} · {item.dest || '去向未定'}
                      </small>
                      <Pill tone={entry?.verified ? 'green' : 'muted'}>{entry?.progress}</Pill>
                    </span>
                    <b>{entry?.title || plainTitle(item.proposal, 60)}</b>
                  </span>
                  <I n="right" size={15} />
                </button>
              )
            })}
            {!report.items.length && <Empty title="报告未列出建议" />}
          </section>
        </div>
      )}
    </div>
  )
}

function Improvements({ a }) {
  const all = allIdeas(a)
  const [q, search] = usePageValue(a, 'idea-search', a.opts.search || '')
  const [id, pick] = usePageValue(a, 'idea-key', a.opts.idea)
  const [filter, select] = usePageValue(a, 'idea-state', '全部')
  const [plan, set] = usePageValue(a, 'idea-plan', a.opts.plan || '')
  const reports = reportsIn(a)
  const items = all.filter(
    (item) =>
      (!plan || item.report.plan === plan) &&
      (filter === '全部' || filter === item.progress) &&
      includes([item.title, item.proposal, item.dest, item.layer, item.cause, ...item.evidence].join(' '), q)
  )
  const row = items.find((item) => item.key === id) || items[0]
  const target = row?.targetRef && lookupRef(a.data, row.targetRef)
  const repo = target && a.data.repos.find(p => p.id === target.repo)
  const sameSite = !row?.targetHost || (repo?.host === row.targetHost && repo.forge === row.targetForge)
  if (!all.length) return emptyReport(a, true)
  const methods = { issue: '需求单', update_personal_config: '个人设置', hint: '提示词', none: '不调整' }
  return (
    <div class="stack g12">
      <div class="wrap review-filter">
        <Filter value={q} onChange={search} label="查找改进" placeholder="查找建议、原因或依据" />
        {reports.length > 1 && (
          <ButtonSelect
            label="来源报告"
            value={plan}
            onChange={set}
            options={[['', '全部报告'], ...reports.map((r) => [r.plan, r.title])]}
          />
        )}
        <ButtonSelect
          label="改进进度"
          value={filter}
          onChange={select}
          options={['全部', ...new Set(all.map((i) => i.progress))].map((t) => [
            t,
            t === '全部' ? '全部进度' : t,
          ])}
        />
        <small>
          {a.scope !== '*' ? '关联报告 · ' : ''}
          {items.length} 项建议
        </small>
      </div>
      {!row ? (
        <Empty title="没有符合条件的改进建议">
          <Button
            onClick={() => {
              select('全部')
              search('')
              set('')
            }}
          >
            清除筛选
          </Button>
        </Empty>
      ) : (
        <div class="review-workspace">
          <SelectionList caption="改进建议" now={row.key}>
            {items.map((item) => (
              <button key={item.key} aria-pressed={row.key === item.key} onClick={() => pick(item.key)}>
                <span class="between">
                  <small>
                    {item.id} · {item.dest || '去向未定'}
                  </small>
                  <Pill tone={item.verified ? 'green' : item.targetRef ? 'blue' : 'muted'}>
                    {item.progress}
                  </Pill>
                </span>
                <b>{item.title || plainTitle(item.proposal, 64)}</b>
                {item.layer && <small>{item.layer}</small>}
              </button>
            ))}
          </SelectionList>
          <section class="box review-detail fix-detail" key={row.key}>
            <div class="between wrap">
              <h3>{row.title || '改进建议 · ' + row.id}</h3>
              <Pill tone={row.verified ? 'green' : 'muted'}>{row.progress}</Pill>
            </div>
            <span class="sub f13">
              {[row.cause, row.layer, row.dest && '去向 · ' + row.dest, methods[row.method] || row.method]
                .filter(Boolean)
                .join('　/　')}
            </span>
            <AuditField label="建议原文">{row.proposal || '未提供'}</AuditField>
            {row.evidence?.length > 0 && (
              <AuditField label="依据">
                <ul>
                  {row.evidence.map((t, n) => (
                    <li key={n}>{t}</li>
                  ))}
                </ul>
              </AuditField>
            )}
            <AuditField label="落实情况">
              {row.confirmed && <p>{row.confirmed}</p>}
              {row.bundle && <p>已成包 · {row.bundle}</p>}
              {row.delivered && <p>已交付 · {row.delivered}</p>}
              {row.targetRef && (
                <p class="line wrap">
                  已关联 {sameSite ? <Ref a={a} link={row.targetRef} /> : row.targetHost + ' · ' + row.targetRef}
                  {sameSite && target?.title} {row.resultSource}
                </p>
              )}
              {row.verified ? (
                <p>{row.verified}</p>
              ) : row.confirmed || row.targetRef || row.bundle || row.delivered ? (
                <p class="sub">效果未验证</p>
              ) : (
                <p class="sub">未读取落实记录</p>
              )}
            </AuditField>
            {['issue', 'new_loop_demand'].includes(row.method) && !row.targetRef && !row.verified && !row.delivered && (
              <DraftAction a={a} source="idea" item={row} />
            )}
            {row.method === 'update_personal_config' && (
              <button
                class="link f13"
                onClick={() => a.go('settings', { tab: '文件与覆盖', expandFile: '个人' })}
              >
                对照个人偏好
                <I n="right" size={14} />
              </button>
            )}
            {row.method === 'hint' && (
              <button class="link f13" onClick={() => a.go('settings', { tab: '提示词' })}>
                对照当前提示词
                <I n="right" size={14} />
              </button>
            )}
            {row.note && (
              <button class="link f13" onClick={() => tabLink(a, '摩擦记录', { note: row.note })}>
                查看相关摩擦
                <I n="arrow" size={13} />
              </button>
            )}
            <div class="review-footer">
              <button
                class="link align-text"
                onClick={() => tabLink(a, '复盘报告', { plan: row.report.plan })}
              >
                来源报告 · {row.report.title}
                <I n="right" size={13} />
              </button>
              <CopyText label="复制建议" text={row.proposal} />
            </div>
          </section>
        </div>
      )}
    </div>
  )
}
function Results({ a }) {
  const [q, search] = usePageValue(a, 'q', '')
  const [state, set] = usePageValue(a, 'result', a.opts.result || '全部')
  const { mode, ended: all } = historyView(a)
  const filtered = all.filter((i) => (state === '全部' || i.closed?.result === state) && findIssue(i, q))
  const [id, pick] = usePageValue(a, 'id', a.opts.target || all[0]?.issue)
  const chosen = filtered.find((i) => i.issue === id) || filtered[0]
  const linked = reportsFor(a.data, chosen)
  if (mode === 'unknown' || (!all.length && mode === 'partial'))
    return (
      <Empty icon="cloud" title={mode === 'unknown' ? '无法核实本范围的交付记录' : '已查范围未发现结单'}>
        <Button onClick={() => a.modal('data')}>核对范围</Button>
      </Empty>
    )
  if (mode === 'unread')
    return (
      <Empty icon="chart" title="本次快照未读取历史">
        <Button onClick={() => a.modal('data')}>查看采集方法</Button>
      </Empty>
    )
  if (!all.length) return <Empty icon="chart" title="暂无已结束需求" />
  return (
    <div class="stack g12">
      <div class="between wrap">
        <Segments
          values={['全部', '完成', '暂停', '放弃'].map((s) => [
            s,
            (s === '全部' && mode === 'partial' ? '已读' : s) +
              ' ' +
              all.filter((i) => s === '全部' || s === i.closed?.result).length,
          ])}
          value={state}
          onChange={set}
          label="收尾结果"
        />
        <Filter value={q} onChange={search} label="搜索历史" placeholder="搜索已结束的需求" />
      </div>
      {!chosen ? (
        <Empty title="没有符合条件的收尾记录">
          {(q || state !== '全部') && (
            <Button
              onClick={() => {
                set('全部')
                search('')
              }}
            >
              清除筛选
            </Button>
          )}
        </Empty>
      ) : (
        <div class="review-workspace">
          <SelectionList caption="交付记录" now={chosen.issue}>
            {filtered.map((i) => (
              <button key={i.issue} aria-pressed={i.issue === chosen.issue} onClick={() => pick(i.issue)}>
                <span class="between">
                  <small>{titleFor(i)}</small>
                  <Pill tone={i.closed?.result === '完成' ? 'green' : 'muted'}>
                    {i.closed?.result || '已结束'}
                  </Pill>
                </span>
                <b>{i.title}</b>
              </button>
            ))}
          </SelectionList>
          <div class="stack g12 review-result" key={chosen.issue}>
            <section class="box review-detail">
              <div class="between wrap">
                <h3>{chosen.title}</h3>
                <button class="link f13" onClick={() => a.open(chosen, 'evidence')}>
                  查看详情
                  <I n="right" size={14} />
                </button>
              </div>
              <div class="wrap">
                <Pill tone="muted">{issueReview(a.data, chosen)}</Pill>
                <span class="sub f13">跨需求 · {reviewOf(a.data, chosen)}</span>
              </div>
              {chosen.review?.key ? (
                <AuditField label="单项复盘回执">
                  <button class="link" onClick={() => a.open(chosen, 'evidence')}>
                    {chosen.review.result} · {chosen.review.key} · 查看依据
                  </button>
                </AuditField>
              ) : chosen.review ? (
                <>
                  <AuditField label="单项结论">{chosen.review.result}</AuditField>
                  <AuditField label="问题依据">{chosen.review.evidence}</AuditField>
                  <AuditField label="后续改进">
                    <p>
                      {chosen.review.next} <Ref a={a} link={chosen.review.ref} />
                    </p>
                  </AuditField>
                </>
              ) : null}
              {linked.map((report) => (
                <button
                  class="link align-text f13"
                  key={report.plan}
                  onClick={() => tabLink(a, '复盘报告', { plan: report.plan })}
                >
                  相关报告 · {report.title} <I n="arrow" size={15} />
                </button>
              ))}
              <div class="review-footer">
                <span>
                  审稿 {chosen.history.review_rounds ?? '—'} 轮　重开 {chosen.history.reopen_count ?? '—'} 次
                </span>
                {!!chosen.design?.text && (
                  <button class="link" onClick={() => a.open(chosen, 'design')}>
                    阅读需求设计
                    <I n="right" size={14} />
                  </button>
                )}
              </div>
            </section>
            <MetricRows i={chosen} />
          </div>
        </div>
      )}
    </div>
  )
}
function Method({ a }) {
  const s = reviewSummary(a.data, a.view.repos)
  const path = retroFiles(a.data)?.waterPath && displayPath(retroFiles(a.data).waterPath, a)
  return (
    <div class="stack g20">
      <div class="between wrap">
        <h2>本机水位</h2>
        {path && (
          <div class="water-file">
            <code>{path}</code>
            <CopyText label="复制路径" text={path} />
          </div>
        )}
      </div>
      <div class="box rows">
        {s.rows.map((r) => (
          <Row
            key={r.repo.id}
            name={uniqueRepo(a.data, r.repo.id)}
            sub={r.at ? '上次盘到 #' + r.high : r.known ? '未设水位' : '水位未核实'}
          >
            {r.outstanding.length > 0 && (
              <span class="f13 sub">在途 {r.outstanding.map((n) => '#' + n).join('、')}</span>
            )}
            {r.unknown.length > 0 && (
              <span class="f13 tinted amber">待核对 {r.unknown.map((n) => '#' + n).join('、')}</span>
            )}
            <button class="link" onClick={() => tabLink(a, '待盘点', { water: r.repo.id })}>
              {r.reason || '待盘点 ' + r.quantity}
              <I n="right" size={15} />
            </button>
          </Row>
        ))}
      </div>
      <ScopeCode
        a={a}
        caption="核对跨需求增量 · 只读"
        cmd="loop retro metrics --all-ended --since-watermark --json"
      />
      <Code caption="本机摩擦 · 只读" text="loop retro notes --json" />
      <div class="between wrap">
        <h2>出仓脱敏</h2>
        <span class="sub f13">未执行检查</span>
      </div>
      <Code caption="检查用法" text="loop retro redact --help" />
      <details class="review-disclosure">
        <summary>
          检查范围与确认条件
          <I n="down" size={14} />
        </summary>
        <p>覆盖所有来源仓，工作树与主检出的脱敏规则取并集。零命中后仍须逐字核对草案。</p>
        <p>转单、外发与推进水位分别确认。浏览不会执行这些操作。</p>
      </details>
      <Button cl="outline" onClick={() => a.go('tools', { category: '复盘与笔记' })}>
        打开复盘工具
      </Button>
    </div>
  )
}
export function Retro({ a }) {
  const [tab, select] = usePageValue(
    a,
    'tab',
    reviewTabs.includes(a.opts.tab) ? a.opts.tab : a.opts.result ? '交付记录' : '待盘点'
  )
  const needsText = ['摩擦记录', '复盘报告', '改进跟踪', '交付记录'].includes(tab)
  useEffect(() => {
    if (needsText) a.loadRetro()
  }, [needsText, a.data.retroId])
  const Panel = [Intake, Friction, Reports, Improvements, Results, Method][reviewTabs.indexOf(tab)] || Intake
  return (
    <div class="stack g20 review-page">
      <div class="config-head">
        <TabStrip label="复盘分类">
          {reviewTabs.map((t) => (
            <button key={t} aria-pressed={t === tab} onClick={() => select(t)}>
              {t}
            </button>
          ))}
        </TabStrip>
      </div>
      {needsText && a.data.retro?.error && <Note tone="amber">{a.data.retro.error}</Note>}
      {needsText && a.data.retroId && !a.data.retro
        ? <span role="status">正在读取复盘资料…</span>
        : <Panel key={tab} a={a} />}
    </div>
  )
}

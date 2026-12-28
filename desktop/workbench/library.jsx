import {
  h,
  Fragment,
  I,
  Button,
  ButtonSelect,
  Segments,
  ProjectMark,
  Note,
  Empty,
  Pill,
  useState,
  usePageValue,
  useRef,
  useLayoutEffect,
  moveRow,
} from './ui.jsx'
import { includes, uniqueRepo, fileLayer } from '../prototype/model.js'
import { singleRepo, personalContext, onlyMe, draftKey } from './scope.js'
import { availableDocs, hasText } from './reading.js'
import { Reader, CopyText } from './reader.jsx'
import { personalUsage } from './scope.js'
import { fileEntry, layerValue } from '../prototype/preferences.js'
const name = (a, p) => (p.isBase ? '我的个人偏好' : uniqueRepo(a.data, p.id))
const loaded = (file) => (hasText(file) ? '有内容' : file?.state || '未采集')
const countFields = (p) => Object.values(p.config.sources).filter((v) => v === '工程').length
function NavItem({ a, p, sub, active, go, title }) {
  return (
    <button class="lib-item" title={p.isBase ? title : p.id} aria-pressed={active} onClick={() => go(p.id)}>
      {p.isBase ? (
        <span class="my-mark">
          <I n="monitor" size={16} />
        </span>
      ) : (
        <ProjectMark id={p.id} size={25} />
      )}
      <span>
        <b class="clip">{title || name(a, p)}</b>
        <small>{sub}</small>
      </span>
      <I n="right" size={14} />
    </button>
  )
}
function LibraryNav({ a, selected, set, hints }) {
  const me = personalContext(a.data),
    id = selected.id
  const [q, search] = usePageValue(a, 'library-q-' + hints, '')
  const repos = a.view.repos.filter((p) => includes(p.id, q)),
    nav = useRef(null)
  const label = hints ? '我的个人提示' : '我的个人偏好'
  useLayoutEffect(() => {
    const list = nav.current,
      active = list?.querySelector('[aria-pressed="true"]')
    if (active && list.scrollHeight > list.clientHeight)
      list.scrollTop = active.offsetTop - list.clientHeight * 0.3
  }, [selected.id])
  return (
    <div class="lib-nav">
      <div class="box lib-list" ref={nav} onKeyDown={(e) => moveRow(e, '.lib-item', true)}>
        <NavItem
          {...{
            a,
            p: me,
            sub: hints ? '本机 · 各工程' : '跨工程的默认设置',
            active: id === onlyMe,
            go: set,
            title: label,
          }}
        />
        <div class="break-label">
          <span>{hints ? '工程提示' : '工程偏好'}</span>
          <span>{a.view.repos.length}</span>
        </div>
        {a.view.repos.length > 6 && (
          <label class="inputWithI">
            <I n="search" size={14} />
            <input
              type="search"
              aria-label="筛选文件所属工程"
              placeholder="搜索工程"
              value={q}
              onInput={(e) => search(e.target.value)}
            />
          </label>
        )}
        {!repos.length && (
          <button class="link pad" onClick={() => search('')}>
            清除筛选
          </button>
        )}
        {repos.map((p) => {
          const n = countFields(p)
          const sub = hints
            ? [hasText(p.library?.team) ? '团队' : '', hasText(p.library?.local) ? '本机分仓' : '']
                .filter(Boolean)
                .join(' · ') || (p.library ? '无有效内容' : '未采集')
            : !p.config.ok
            ? '待核查'
            : n
            ? `固定 ${n} 项` + (p.config.conflicts ? ' · ' + p.config.conflicts + ' 项不同' : '')
            : p.config.files?.工程 === '未配置'
            ? '沿用默认'
            : '未发现显式设置'
          return <NavItem key={p.id} {...{ a, p, sub, active: id === p.id, go: set }} />
        })}
      </div>
      <div class="lib-select">
        <ButtonSelect
          label="阅读对象"
          value={id}
          onChange={set}
          options={[[onlyMe, label], ...a.view.repos.map((p) => [p.id, name(a, p)])]}
        />
      </div>
      {a.scope !== '*' && (
        <button
          class="link f13"
          onClick={() => a.choose('*', 'settings', { tab: hints ? '提示词' : '文件与覆盖' })}
        >
          查看所有工程
          <I n="right" size={13} />
        </button>
      )}
      {!hints ? (
        <div class="lib-guides">
          <h3>覆盖顺序</h3>
          <div class="inherit-line">
            <span>内置默认</span>
            <I n="arrow" size={13} />
            <span>个人</span>
            <I n="arrow" size={13} />
            <b>工程</b>
          </div>
          <button
            class="link"
            onClick={() => a.config('工程与轨道', selected.isBase ? undefined : selected.id)}
          >
            仓库登记与轨道
            <I n="right" size={14} />
          </button>
        </div>
      ) : (
        <div class="lib-guides">
          <h3>追加顺序</h3>
          <div class="inherit-line">
            <span>团队</span>
            <I n="arrow" size={13} />
            <span>本机分仓</span>
            <I n="arrow" size={13} />
            <b>个人</b>
          </div>
          <button class="link" onClick={() => a.go('retro', { tab: '摩擦记录' })}>
            查看摩擦记录
            <I n="right" size={14} />
          </button>
        </div>
      )}
    </div>
  )
}
function FilePath({ path, a, displayPath }) {
  const value = displayPath(path, a)
  return (
    <div class="file-path">
      <I n="file" size={15} />
      <code>{value}</code>
      {path && <CopyText text={value} label="复制路径" />}
    </div>
  )
}
function TextState({ file, doc, kind }) {
  const status = loaded(file)
  const missing = status === '未配置'
  return (
    <Empty
      icon="file"
      title={missing ? '没有单独设置' + doc : doc + ' · ' + status}
      desc={!missing && status !== '空文件' ? '请重新读取。' : undefined}
    />
  )
}
function Hints({ a, p, kit }) {
  const docs = availableDocs(a.data, p)
  const projectDocs = docs.slice(0, 2)
  const [mode, choice] = usePageValue(
    a,
    p.isBase ? 'hint-personal' : 'hint-project',
    ['team', 'local', 'mix'].includes(a.opts.hint)
      ? a.opts.hint
      : hasText(projectDocs[0].file) || !hasText(projectDocs[1].file)
      ? 'team'
      : 'local'
  )
  const current = p.isBase ? 'personal' : mode,
    entry = docs.find((d) => d.id === current)
  const combined = docs.filter((d) => hasText(d.file))
  const merged = combined.map((d) => '# ' + d.title + '\n\n' + d.file.text).join('\n\n')
  const options = [
    ['team', '团队'],
    ['local', '本机分仓'],
    ['mix', '合并阅读'],
  ]
  const file =
    current === 'mix' ? { text: merged, state: combined.length ? '有内容' : '无可读内容' } : entry?.file
  const title = p.isBase ? '我的个人提示' : name(a, p)
  const key = 'hints:' + p.id + ':' + current
  return (
    <div class="lib-content stack g12">
      <div class="between wrap">
        <div class="line g8">
          <h2>{title}</h2>
          {!p.isBase && entry?.scope && <Pill tone="muted">{entry.scope}</Pill>}
        </div>
        {!p.isBase && <Segments label="提示来源" values={options} value={mode} onChange={choice} />}
      </div>
      {entry ? (
        <FilePath a={a} path={file?.path} displayPath={kit.displayPath} />
      ) : (
        <div class="hint-sources">
          {docs.map((d, index) => (
            <Fragment key={d.id}>
              {index > 0 && <I n="arrow" size={14} />}
              <span class={hasText(d.file) ? '' : 'sub'}>
                {d.short} · {loaded(d.file)}
              </span>
            </Fragment>
          ))}
        </div>
      )}
      {docs.filter(d => !entry || d === entry).flatMap(d =>
        (d.file?.notices || []).map(note => <Note tone="amber" key={d.id + note}>{d.short} · {note}</Note>))}
      {hasText(file) ? (
        <Reader
          key={key}
          label={title}
          text={file.text}
          memory={a.values}
          stateKey={key}
          initial={
            a.opts.hint === current && (!a.opts.documentRepo || a.opts.documentRepo === p.id)
              ? a.opts.readTerm
              : ''
          }
        />
      ) : (
        <TextState doc={entry?.title || '合并阅读'} file={file} kind="hints" />
      )}
      {file?.text?.includes('〔内容已隐藏〕') && <small>部分疑似敏感内容已隐藏。</small>}
    </div>
  )
}
function ValueTable({ a, p, kit, mode }) {
  const { configItems, source, get, raw, cardEdit, cs } = kit
  const personal = p.isBase
  const rows = configItems
    .filter((f) => !f.prop && (!f.only || personal || mode === 'compare'))
    .map((f) => {
      const origin = source(p, f),
        value = get(p, f)
      const explicitNull = f.kind === 'model' && a.data.personalConfig?.declarations?.[f.key] === null
      const personalValue = explicitNull ? { value: null } : fileEntry(p, f, '个人', origin, value)
      const entry = personal ? personalValue : fileEntry(p, f, '工程', origin, value)
      return { f, value, origin, entry, personalValue }
    })
  const [q, search] = usePageValue(a, 'pref-field-' + p.id, '')
  const [diff, toggle] = usePageValue(a, 'pref-only-' + p.id, !personal && countFields(p) > 0)
  const [kind, group] = usePageValue(a, 'pref-type-' + p.id, '全部')
  const relevant = rows.filter((r) => mode === 'compare' || r.entry)
  const kinds = ['全部', ...new Set(relevant.map((r) => r.f.tab))]
  const fixed = countFields(p)
  const category = kinds.includes(kind) ? kind : '全部'
  const selected = relevant.filter(
    ({ f, value, personalValue, origin }) =>
      (category === '全部' || category === f.tab) &&
      (!diff || mode !== 'compare' || origin === '工程') &&
      includes([f.label, f.key, f.group, f.tab, raw(value, f), raw(personalValue?.value, f)].join(' '), q)
  )
  if (!p.config.ok)
    return <Empty icon="alert" title="当前无法校验偏好" desc="可以先看原文，生效值需在校验通过后才能判断。" />
  if (!relevant.length)
    return <Empty icon="tune" title={personal ? '未发现单独设置的个人偏好' : '当前仓没有单独设置的偏好'} />
  const clear = () => {
    search('')
    group('全部')
    toggle(false)
  }
  return (
    <div class="library-values stack g12">
      <div class="wrap g8">
        <label class="inputWithI">
          <I n="search" size={15} />
          <input
            type="search"
            value={q}
            placeholder="查名称、值或字段"
            aria-label="查找本层字段"
            onInput={(e) => search(e.target.value)}
          />
        </label>
        <ButtonSelect
          label="偏好类别"
          value={category}
          options={kinds.map((t) => [t, t === '全部' ? '全部类别' : t])}
          onChange={group}
        />
        {mode === 'compare' && fixed > 0 && (
          <button
            class={'choice ' + (diff ? 'chosen' : '')}
            aria-pressed={diff}
            onClick={() => toggle(!diff)}
          >
            只看工程设置 {fixed}
          </button>
        )}
        {(!diff || !!q || kind !== '全部' || mode !== 'compare') && (
          <small role="status">{selected.length} 项</small>
        )}
      </div>
      {selected.length ? (
        <div class={'box library-scroll ' + (mode === 'compare' ? 'levels' : '')}>
          <div class="value-head lib-fields">
            <span>配置项</span>
            {mode === 'compare' ? (
              <>
                <span>个人设置</span>
                <span>工程设置</span>
                <span>最终生效</span>
              </>
            ) : (
              <>
                <span>{personal ? '我的个人默认' : '工程设置'}</span>
                <span>{personal ? '使用情况' : '与个人对照'}</span>
              </>
            )}
          </div>
          {selected.map(({ f, value, origin, entry, personalValue }) => {
            const note = p.config.same_value?.includes(f.key) ? '工程同值' : personalValue?.note
            const usage = personal ? personalUsage(a.data, f, source) : ''
            const layer = personal ? '个人' : '工程'
            const unresolved = origin === '未核实'
            return (
              <button
                key={f.key}
                title={f.key}
                class="lib-fields lib-field"
                onClick={() => cardEdit(a, p, f, f.only || (mode === 'compare' ? undefined : layer))}
              >
                <span class="stack g4">
                  <b>
                    {f.label}
                    {a.edits[draftKey(p, layer, f.key)] && <i class="draft-dot" />}
                  </b>
                  {q.trim() && includes(f.key, q) && !includes(f.label, q) && <code>{f.key}</code>}
                </span>
                {mode === 'compare' ? (
                  <>
                    <span>{personalValue ? raw(personalValue.value, f) : unresolved ? '未核实' : '—'}</span>
                    <span class={origin === '工程' ? 'tinted violet' : 'sub'}>
                      {f.only ? '不适用' : origin === '工程' ? raw(value, f) : unresolved ? '未核实' : '继承'}
                      {note && <small>{note === '工程同值' ? '固定同值' : '覆盖个人'}</small>}
                    </span>
                    <span>
                      <b>{raw(value, f)}</b>
                      {cs(origin)}
                    </span>
                  </>
                ) : (
                  <>
                    <span>
                      <b>{raw(entry.value, f)}</b>
                    </span>
                    <span>
                      {personal
                        ? usage
                        : note === '工程同值'
                        ? '固定同值'
                        : personalValue
                        ? '个人为 ' + raw(personalValue.value, f)
                        : '个人未设'}
                    </span>
                  </>
                )}
                <I n={f.lock ? 'lock' : 'right'} size={14} />
              </button>
            )
          })}
        </div>
      ) : (
        <Empty icon="search" title="没有匹配的设置">
          <Button cl="sm" onClick={clear}>
            清除筛选
          </Button>
        </Empty>
      )}
    </div>
  )
}
function Prefs({ a, p, kit }) {
  const isBase = p.isBase
  const file = isBase ? a.data.library?.personal : p.library?.project
  const [mode, show] = usePageValue(
    a,
    isBase ? 'file-mode-personal' : 'file-mode-project',
    a.opts.raw ? 'raw' : isBase ? 'values' : 'compare'
  )
  const choices = isBase
    ? [
        ['values', '已设偏好'],
        ['raw', '原文'],
      ]
    : [
        ['compare', '层级对照'],
        ['values', '本仓设置'],
        ['raw', '原文'],
      ]
  const key = 'pref-doc:' + p.id
  const notices = [p.config.file?.error, ...(p.config.notices || [])].filter(Boolean)
  return (
    <div class="lib-content stack g12">
      <div class="between wrap">
        <div class="line g8">
          <h2>{name(a, p)}</h2>
          {!p.isBase && (
            <Pill tone={countFields(p) ? 'violet' : 'muted'}>
              {!p.config.ok ? '待核查' : countFields(p) ? '工程固定 ' + countFields(p) + ' 项' : '沿用默认'}
            </Pill>
          )}
        </div>
        <Segments label="偏好视图" values={choices} value={mode} onChange={show} />
      </div>
      <FilePath
        a={a}
        path={file?.path || fileLayer(a.data, p, isBase ? '个人' : '工程')}
        displayPath={kit.displayPath}
      />
      {notices.map(note => <Note tone="amber" key={note}>{note}</Note>)}
      {mode === 'raw' ? (
        hasText(file) ? (
          <>
            <Reader
              key={key}
              memory={a.values}
              stateKey={key}
              label={name(a, p)}
              flat
              lang="YAML"
              text={file.text}
              initial={
                a.opts.documentRepo === p.id || (!a.opts.documentRepo && isBase) ? a.opts.readTerm : ''
              }
            />
            {file.text.includes('〔内容已隐藏〕') && <small>部分疑似敏感内容已隐藏。</small>}
          </>
        ) : (
          <TextState doc="偏好原文" file={file} />
        )
      ) : (
        <ValueTable key={p.id} {...{ a, p, kit, mode }} />
      )}
    </div>
  )
}
export function Library({ a, hints = false, kit }) {
  const me = personalContext(a.data)
  const initial =
    (!hints && a.opts.expandFile === '个人') || (hints && a.opts.hint === 'personal')
      ? onlyMe
      : a.opts.documentRepo || singleRepo(a)?.id || onlyMe
  const [which, choose] = usePageValue(a, 'library-' + hints, initial)
  const set = id => {
    if (which === id) return
    for (const key of Object.keys(a.values)) {
      if (key.startsWith(hints ? 'hints:' : 'pref-doc:')) delete a.values[key]
    }
    choose(id)
  }
  const p = a.view.repos.find((p) => p.id === which) || me
  if (a.data.configError) return <Note tone="amber">{a.data.configError}</Note>
  if (a.data.configId && !a.data.library) return <span role="status">正在读取原文…</span>
  return (
    <div class="lib-grid">
      <LibraryNav {...{ a, selected: p, set, hints }} />
      {hints ? <Hints key={p.id} {...{ a, p, kit }} /> : <Prefs key={p.id} {...{ a, p, kit }} />}
    </div>
  )
}

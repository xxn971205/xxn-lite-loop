import { useDocument } from './documents.jsx'
import {
  h,
  Fragment,
  I,
  Button,
  Segments,
  Dialog,
  IconButton,
  Empty,
  Pill,
  ButtonSelect,
  useLayoutEffect,
  useEffect,
  useRef,
  useState,
} from './ui.jsx'
import { blocks, sections, designStatus, baselineLabel, checkedVersion } from './reading.js'

function marked(str, query) {
  if (!query) return str
  const chunks = [],
    needle = query.toLowerCase(),
    s = str.toLowerCase()
  let start = 0,
    end
  while ((end = s.indexOf(needle, start)) >= 0) {
    chunks.push(str.slice(start, end), <mark key={end}>{str.slice(end, end + query.length)}</mark>)
    start = end + query.length
  }
  return chunks.length ? [...chunks, str.slice(start)] : str
}
function inline(s, q) {
  const chunks = s.split(/(`[^`\n]+`|\*\*[^*\n]+\*\*|!?\[[^\]\n]+\]\([^)\n]+\))/g)
  return chunks.map((t, k) => {
    if (k % 2 === 0) return marked(t, q)
    if (t.startsWith('`')) return <code key={k}>{marked(t.slice(1, -1), q)}</code>
    if (t.startsWith('**')) return <strong key={k}>{marked(t.slice(2, -2), q)}</strong>
    return (
      <span key={k} class="read-reference">
        {marked(t.slice(t.indexOf('[') + 1, t.indexOf('](')), q)}
      </span>
    )
  })
}
function RichText({ lines, query: q }) {
  return blocks(lines).map((s, n) => {
    const t = s.text && inline(s.text, q)
    if (s.kind === 'code') return <pre key={n}>{marked(s.text, q)}</pre>
    if (s.kind === 'table')
      return (
        <div key={n} class="read-table" tabIndex="0" role="group" aria-label="正文表格">
          <table>
            <thead>
              <tr>
                {s.head.map((v, k) => (
                  <th key={k}>{inline(v, q)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {s.rows.map((row, k) => (
                <tr key={k}>
                  {row.map((v, j) => (
                    <td key={j}>{inline(v, q)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )
    if (s.kind === 'list')
      return (
        <ul key={n}>
          {s.items.map((v, k) => (
            <li key={k} style={{ paddingLeft: Math.min(6, v.indent) * 7 + 'px' }}>
              <span aria-hidden="true">{s.order ? v.label : '•'}</span>
              <div>{inline(v.text, q)}</div>
            </li>
          ))}
        </ul>
      )
    if (s.kind === 'heading') return <h4 key={n}>{t}</h4>
    if (s.kind === 'rule') return <hr key={n} />
    if (s.kind === 'quote') return <blockquote key={n}>{t}</blockquote>
    return <p key={n}>{t}</p>
  })
}
export function CopyText({ text, label = '复制全文', showKey = false }) {
  const [state, set] = useState(''),
    timer = useRef()
  useEffect(() => {
    set('')
    return () => clearTimeout(timer.current)
  }, [text])
  async function copy() {
    let ok = false
    try {
      await navigator.clipboard.writeText(text)
      ok = true
    } catch {
      const input = document.createElement('textarea')
      input.style.cssText = 'position:fixed;top:0;left:0;opacity:0'
      const prev = document.activeElement
      ;(prev.closest('dialog') || document.body).append(input)
      input.value = text
      input.select()
      try {
        ok = document.execCommand('copy')
      } catch {}
      input.remove()
      prev.focus({ preventScroll: true })
    }
    set(ok ? '已复制' : '请手动复制')
    clearTimeout(timer.current)
    timer.current = setTimeout(() => set(''), 2300)
  }
  return (
    <Button
      cl={'ghost sm' + (showKey ? ' copy-field-key' : '')}
      title={label}
      onClick={copy}
      icon={state === '已复制' ? 'check' : 'copy'}
      aria-label={label}
    >
      <span aria-live="polite">{state || (showKey ? <code>{text}</code> : label)}</span>
    </Button>
  )
}
// The original remains available even when the reading view does not know
// a Markdown extension. Keep section and scroll position when switching modes.
export function Reader({
  text,
  initial = '',
  memory,
  flat = false,
  startRaw = false,
  lang = 'Markdown',
  label = '文档',
  context = '',
  stateKey = 'body',
}) {
  const memo = memory?.[stateKey] || {},
    buffer = useRef(null),
    root = useRef(null),
    viewport = useRef(null),
    position = useRef(null),
    findBox = useRef(null),
    [wide, enlarge] = useState(false),
    [font, resize] = useState(memo.font || 16)
  if (!buffer.current || buffer.current.text !== text)
    buffer.current = { text, list: flat ? [{ title: '原文', level: 0, source: text }] : sections(text) }
  const list = buffer.current.list
  const [raw, mode] = useState(flat || (memo.raw ?? startRaw)),
    [value, input] = useState(memo.value ?? initial),
    query = value.trim()
  const [at, select] = useState(memo.at || 0),
    [result, found] = useState({ index: 0, total: 0 }),
    current = useRef(0),
    anchor = useRef(null),
    first = useRef(true)
  const visible = list.length > 1
  const keep = (delta) => {
    if (memory) memory[stateKey] = { ...memory[stateKey], ...delta }
  }
  function jump(index, focus = false) {
    const el = root.current,
      item = el?.children[index]
    if (!item) return
    el.scrollTop += item.getBoundingClientRect().top - el.getBoundingClientRect().top - 12
    anchor.current = { index, top: el.scrollTop }
    if (focus) item.focus({ preventScroll: true })
    select(index)
    keep({ at: index, scroll: el.scrollTop })
  }
  function matches(delta = 0, initialIndex) {
    const nodes = root.current?.querySelectorAll('mark') || [],
      total = nodes.length
    let next = 0
    if (total) {
      const pos = initialIndex ?? (delta ? current.current + delta : 0)
      next = ((pos % total) + total) % total
      root.current.querySelector('mark.found')?.classList.remove('found')
      const node = nodes[next]
      node.classList.add('found')
      const el = root.current,
        rect = node.getBoundingClientRect(),
        box = el.getBoundingClientRect()
      if (rect.top < box.top + 6 || rect.bottom > box.bottom - 6)
        el.scrollTop += rect.top - box.top - Math.min(box.height * 0.3, 92)
    }
    current.current = next
    keep({ index: next })
    found({ index: next, total })
  }
  useLayoutEffect(() => {
    if (first.current && memo.scroll != null) {
      root.current.scrollTop = memo.scroll
      anchor.current = { index: at, top: root.current.scrollTop }
    }
    if (query && !raw && text.toLowerCase().includes(query.toLowerCase()) && !root.current.querySelector('mark')) {
      mode(true)
      return
    }
    if (query) matches(0, first.current || memo.value === value ? memo.index : 0)
    else if (first.current && memo.scroll == null && at) jump(Math.min(at, list.length - 1))
    first.current = false
    keep({ raw, value })
  }, [query, raw, text])
  function spy(e) {
    const el = e.currentTarget
    if (!visible) {
      keep({ scroll: el.scrollTop })
      return
    }
    if (anchor.current && Math.abs(el.scrollTop - anchor.current.top) < 1) return
    anchor.current = null
    const top = el.getBoundingClientRect().top + 25
    const index = Array.from(el.children).reduce(
      (prev, section, n) => (section.getBoundingClientRect().top <= top ? n : prev),
      0
    )
    const picked =
      el.scrollHeight > el.clientHeight && el.scrollHeight - el.scrollTop - el.clientHeight <= 1
        ? list.length - 1
        : index
    if (at !== picked) select(picked)
    keep({ at: picked, scroll: el.scrollTop })
  }
  function toggle(next) {
    const el = root.current
    const top = el.children[at]?.getBoundingClientRect().top - el.getBoundingClientRect().top
    const ratio = Math.max(0, -top / (el.children[at]?.offsetHeight || 1))
    if (next === raw) return
    mode(next)
    if (!query)
      requestAnimationFrame(() => {
        if (!root.current) return
        jump(at)
        el.scrollTop += ratio * el.children[at].offsetHeight
        anchor.current = { index: at, top: el.scrollTop }
        keep({ at, scroll: el.scrollTop })
      })
  }
  function reflow(change) {
    const el = root.current,
      section = el?.children[at]
    if (section) {
      const edge = el.getBoundingClientRect().top
      const child = [...section.children].findIndex((v) => v.getBoundingClientRect().bottom > edge + 10)
      const point = section.children[child] || section
      position.current = {
        at,
        child,
        fraction: (edge - point.getBoundingClientRect().top) / Math.max(1, point.offsetHeight),
      }
    }
    change()
  }
  function closeWide() {
    reflow(() => enlarge(false))
  }
  useLayoutEffect(() => {
    const marker = position.current
    if (!marker) return
    position.current = null
    const el = root.current,
      section = el.children[marker.at]
    if (query) matches(0, current.current)
    else if (section) {
      const point = section.children[marker.child] || section
      el.scrollTop +=
        point.getBoundingClientRect().top -
        el.getBoundingClientRect().top +
        marker.fraction * point.offsetHeight
      anchor.current = { index: marker.at, top: el.scrollTop }
      keep({ scroll: el.scrollTop, at: marker.at })
    }
    keep({ font })
    if (!wide) viewport.current?.querySelector('.open-reader')?.focus({ preventScroll: true })
  }, [wide, font])
  useLayoutEffect(() => {
    const toc = viewport.current?.querySelector('.read-index')
    const item = toc?.querySelector('[aria-current]')
    if (!item || toc.scrollHeight <= toc.clientHeight) return
    const box = toc.getBoundingClientRect(),
      r = item.getBoundingClientRect()
    if (r.top < box.top) toc.scrollTop += r.top - box.top - 6
    if (r.bottom > box.bottom) toc.scrollTop += r.bottom - box.bottom + 6
  }, [at, wide])
  function shortcut(e) {
    if (
      (e.metaKey || e.ctrlKey) &&
      e.key.toLowerCase() === 'f' &&
      !e.shiftKey &&
      !e.altKey &&
      !e.isComposing && e.keyCode !== 229
    ) {
      e.preventDefault()
      e.stopPropagation()
      findBox.current?.focus()
      findBox.current?.select()
    }
  }
  const surface = (
    <div
      class={'reader' + (visible ? ' with-index' : '')}
      ref={viewport}
      role="region"
      aria-label={label}
      onKeyDown={shortcut}
    >
      <div class="read-tools">
        {!flat ? (
          <Segments
            label="正文显示方式"
            values={[
              [false, '阅读'],
              [true, '原文'],
            ]}
            value={raw}
            onChange={toggle}
          />
        ) : (
          <strong>{lang}</strong>
        )}
        <div class="inside-find">
          <I n="search" size={15} />
          <input
            type="text"
            ref={findBox}
            aria-label="查找正文"
            placeholder="查找正文"
            value={value}
            onInput={(e) => input(e.target.value)}
            onKeyDown={(e) => {
              if (e.isComposing || e.keyCode === 229) return
              if (e.key === 'Enter' && query) {
                e.preventDefault()
                matches(e.shiftKey ? -1 : 1)
              }
              if (e.key === 'Escape' && value) {
                e.preventDefault()
                e.stopPropagation()
                input('')
              }
            }}
          />
          {query && (
            <>
              <span aria-live="polite">
                {result.total ? `${result.index + 1}/${result.total}` : '无匹配'}
              </span>
              <IconButton
                icon="up"
                size={14}
                label="上一处"
                onClick={() => matches(-1)}
                disabled={!result.total}
              />
              <IconButton
                icon="down"
                size={14}
                label="下一处"
                onClick={() => matches(1)}
                disabled={!result.total}
              />
              <IconButton icon="x" size={14} label="清除正文搜索" onClick={() => input('')} />
            </>
          )}
        </div>
        <CopyText text={text} />
        {!wide && (
          <IconButton
            cl="open-reader"
            icon="expand"
            label="专注阅读"
            onClick={() => reflow(() => enlarge(true))}
          />
        )}
      </div>
      {visible && (
        <div class="read-mobile">
          <ButtonSelect
            value={at}
            onChange={(v) => jump(Number(v), true)}
            options={list.map((s, k) => [k, s.title])}
            label="跳到章节"
          />
        </div>
      )}
      <div class="read-main">
        {visible && (
          <nav aria-label="正文目录" class="read-index">
            <span>目录</span>
            {list.map((s, k) => (
              <button
                key={k}
                title={s.title}
                aria-current={at === k ? 'location' : undefined}
                onClick={() => jump(k, true)}
              >
                <span>{s.title}</span>
              </button>
            ))}
          </nav>
        )}
        <div
          tabIndex="0"
          aria-label={label + '内容'}
          data-first={wide ? true : undefined}
          role="region"
          class={'read-pages' + (raw ? ' raw' : '')}
          ref={root}
          onScroll={spy}
        >
          {list.map((s, k) => (
            <section class="reading-copy" tabIndex="-1" key={k} aria-label={s.title}>
              {raw ? (
                <pre>{marked(s.source, query)}</pre>
              ) : (
                <>
                  {s.level > 0 && <h3>{marked(s.title, query)}</h3>}
                  <RichText lines={s.lines} query={query} />
                </>
              )}
            </section>
          ))}
        </div>
      </div>
    </div>
  )
  if (!wide) return surface
  const heading = context ? label + ' · ' + context : label
  return (
    <>
      <div aria-hidden="true" class="reader" />
      <Dialog cl="reading-focus" label={'专注阅读 · ' + heading} close={closeWide}>
        <header class="dialog-title" onKeyDown={shortcut}>
          <b class="clip" title={heading}>
            {heading}
          </b>
          <Segments
            label="正文字号"
            values={[
              [14, '小'],
              [16, '中'],
              [19, '大'],
            ]}
            value={font}
            onChange={(v) => {
              if (v !== font) reflow(() => resize(v))
            }}
          />
          <IconButton icon="x" label="退出专注阅读" onClick={closeWide} />
        </header>
        <div class="expanded-surface" style={{ '--type-size': font + 'px' }}>
          {surface}
        </div>
      </Dialog>
    </>
  )
}
export function DesignText({ a, i, readTerm, shelf = false }) {
  const message = useDocument(a, i)
  const doc = i.design?.text || i.requestText,
    design = !!i.design?.text
  if (!doc)
    return (
      <Empty
        icon="book"
        title={message || (i.detail && !i.design ? '需求原文缺失' : designStatus(i))}
        desc={!message && i.design ? '没有与该版本匹配的正文。' : undefined}
      />
    )
  return (
    <div class="design-text">
      <div class="between wrap">
        <div class="flex g8 wrap">
          <Pill tone={design ? 'blue' : 'muted'}>
            {design ? '需求设计' + (i.design.version != null ? ' v' + i.design.version : '') : '需求原文'}
          </Pill>
          {i.design && (
            <span class="sub f13">
              {!design && i.design.version != null ? '设计 v' + i.design.version + ' · ' : ''}
              {baselineLabel(i.design)}
            </span>
          )}
        </div>
        {i.detail && <small>{i.detail.host} · {i.issue} · {i.detail.source || '来源未记录'}</small>}
        {!a.demo && checkedVersion(i.design) && <small>已核对版本 · {i.design.hash} · 设计 {i.design.design_hash} · 测试 {i.design.te_hash}</small>}
      </div>
      <Reader
        key={i.issue}
        text={doc}
        label={design ? '需求设计' : '需求原文'}
        context={'#' + i.number + ' ' + i.title}
        memory={a.values}
        stateKey={shelf ? 'shelf:' + i.issue + ':' + (readTerm || '') : 'text:' + i.issue}
        initial={readTerm || ''}
      />
      {doc.includes('〔内容已隐藏〕') && <small>部分疑似敏感内容已隐藏。</small>}
    </div>
  )
}

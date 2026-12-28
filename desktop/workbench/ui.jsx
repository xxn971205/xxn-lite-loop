import { h, Fragment } from '../prototype/vendor/preact.mjs'
import { useEffect, useRef, useState, useLayoutEffect } from '../prototype/vendor/hooks.mjs'
export { h, Fragment, useEffect, useRef, useState, useLayoutEffect }
// Only opt in non-destructive view state such as filters, tabs and scroll context.
export function usePageValue(a, key, initial) {
  const [value, set] = useState(() =>
    Object.hasOwn(a.values, key) ? a.values[key] : typeof initial === 'function' ? initial() : initial
  )
  useLayoutEffect(() => {
    a.values[key] = value
  }, [a.values, key, value])
  return [value, set]
}
const paths = {
  home: 'M4 3.5h6v8H3.5V4a.5.5 0 0 1 .5-.5ZM14 3.5h6a.5.5 0 0 1 .5.5v4H14ZM3.5 15.5H10v5H4a.5.5 0 0 1-.5-.5ZM14 12h6.5v8a.5.5 0 0 1-.5.5h-6Z',
  inbox:
    'M3 14 6.3 5h11.4L21 14v4.5a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 18.5ZM3 14h5.5l1.5 2h4l1.5-2H21',
  stack: 'm12 3 10 5-10 5L2 8ZM2 12l10 5 10-5M2 16l10 5 10-5',
  list: 'M9 5h12M9 12h12M9 19h12M3 5h1m-1 7h1m-1 7h1',
  run: 'M2 12h4l3.5-9 5 18 3.5-9h4',
  chart: 'M4 4v16h17M8.5 15v-4m5 4V6m5 9V9',
  folder: 'M3 6a2 2 0 0 1 2-2h4.3l2.4 2.6H19a2 2 0 0 1 2 2V18a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2ZM3 10h18',
  settings:
    'M10 3h4l.6 2.3 2.1 1.2 2.3-.6 2 3.4-1.8 1.8v2.1l1.8 1.7-2 3.5-2.4-.6-2 1.1L14 21h-4l-.7-2.2-2.1-1.1-2.3.6-2-3.5 1.9-1.7V11L3 9.4 5 6l2.3.6 2-1.2ZM15 12a3 3 0 1 0-6 0 3 3 0 0 0 6 0Z',
  tune: 'M3 7h8m5 0h5M3 17h4m5 0h9M16 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0ZM12 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Z',
  help: 'M21 12A9 9 0 1 1 3 12a9 9 0 0 1 18 0ZM9.5 9a2.6 2.6 0 1 1 4.1 2.3c-1.1.7-1.6 1-1.6 2.1m0 3.1h.01',
  panel: 'M3 6a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2ZM9 4v16',
  search: 'M17 10.5A6.5 6.5 0 1 1 4 10.5a6.5 6.5 0 0 1 13 0ZM15.5 15.5 21 21',
  right: 'm9 6 6 6-6 6',
  left: 'm15 6-6 6 6 6',
  down: 'm6 9 6 6 6-6',
  up: 'm6 15 6-6 6 6',
  arrow: 'M4 12h16m-6-6 6 6-6 6',
  back: 'M20 12H4m6-6-6 6 6 6',
  expand: 'M3 9V4a1 1 0 0 1 1-1h5m6 0h5a1 1 0 0 1 1 1v5m0 6v5a1 1 0 0 1-1 1h-5m-6 0H4a1 1 0 0 1-1-1v-5',
  upRight: 'm6 18 12-12M6 6h12v12',
  plus: 'M5 12h14M12 5v14',
  x: 'M6 6l12 12M18 6 6 18',
  check: 'm4 12 5 5L20 6',
  ok: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Zm-13 0 3 3 5-6',
  merge:
    'M6 9a3 3 0 1 0 0-6 3 3 0 0 0 0 6Zm0 12a3 3 0 1 0 0-6 3 3 0 0 0 0 6Zm12 0a3 3 0 1 0 0-6 3 3 0 0 0 0 6ZM6 9v6M9 6a9 9 0 0 1 9 9',
  branch: 'M6 3v12m3 3a3 3 0 1 1-6 0 3 3 0 0 1 6 0Zm12-12a3 3 0 1 1-6 0 3 3 0 0 1 6 0ZM9 18a9 9 0 0 0 9-9',
  file: 'M6 3h8l5 5v12a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1Zm8 0v6h5M9 13h6m-6 4h4',
  review: 'M6 3h8l5 5v12a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1Zm8 0v6h5M9 14l2 2 4-4',
  shield: 'M12 3 4 6v5q0 6.8 8 10 8-3.2 8-10V6Zm-3.5 9 2.5 2.5 4.5-5',
  alert:
    'M10.4 4a1.8 1.8 0 0 1 3.2 0l8.1 14a1.6 1.6 0 0 1-1.4 2.4H3.7A1.6 1.6 0 0 1 2.3 18ZM12 9v4m0 3.4h.01',
  stop: 'M8 3h8l5 5v8l-5 5H8l-5-5V8ZM12 7v6m0 3.5h.01',
  clock: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 7v5l3 2',
  pause: 'M9 7v10m6-10v10M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z',
  play: 'm8 5 11 7-11 7Z',
  live: 'M21 12h-9V3a9 9 0 0 1 9 9ZM20.5 15A9 9 0 1 1 9 3.5',
  progress: 'M12 3a9 9 0 1 1-8.6 6.4M5.5 5.7l.1-.1M12 7v5l3 2',
  empty: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM8 12h8',
  dot: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z',
  info: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 11v5m0-9h.01',
  data: 'M20 6c0 4-16 4-16 0s16-4 16 0ZM4 6v12c0 4 16 4 16 0V6M4 12c0 4 16 4 16 0',
  cloud: 'M6 18h12a4.5 4.5 0 1 0-.5-9 6.5 6.5 0 0 0-12.6 1A4.1 4.1 0 0 0 6 18Z',
  sun: 'M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM12 2v2m0 16v2m10-10h-2M4 12H2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5',
  moon: 'M21 13.5A9 9 0 1 1 10.5 3 8 8 0 0 0 21 13.5Z',
  monitor: 'M3 5h18v12H3zM12 17v4m-4 0h8',
  terminal: 'm5 6 6 6-6 6m8 0h7',
  copy: 'M9 9h11v11H9zM15 5V3H3v12h2',
  edit: 'm15 5 4 4m-15 7L17 3l4 4L8 20l-5 1Z',
  filter: 'M3 6h18M6 12h12M9 18h6',
  board: 'M3 4h7v16H3zM14 4h7v11h-7z',
  sort: 'M8 19V4m-4 4 4-4 4 4m4-3v15m-4-4 4 4 4-4',
  repeat: 'M3 11a9 9 0 0 1 15.7-5L21 9m0-6v6h-6m6 4a9 9 0 0 1-15.7 5L3 15m0 6v-6h6',
  book: 'M12 6c-3-2-6-2-10-1v14c4-1 7-1 10 1 3-2 6-2 10-1V5c-4-1-7-1-10 1Zm0 0v14',
  grid: 'M4 4h6v6H4zm10 0h6v6h-6zM4 14h6v6H4zm10 0h6v6h-6z',
  team: 'M14 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0ZM3 20v-1a6 5 0 0 1 6-5h2a6 5 0 0 1 6 5v1M17 5a3 3 0 0 1 0 6m2 4a4 4 0 0 1 2 4v1',
  lock: 'M5 10h14v11H5ZM8 10V7a4 4 0 1 1 8 0v3m-4 5v2',
  note: 'M5 3h14a1 1 0 0 1 1 1v11l-6 6H5a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1ZM14 21v-6h6m-12-7h8m-8 4h4',
  tray: 'M3 15v5h18v-5M12 3v12m-5-5 5 5 5-5',
  cpu: 'M6 6h12v12H6zM10 10h4v4h-4zM3 9h3m-3 6h3m12-6h3m-3 6h3M9 3v3m6-3v3m0 12v3m-6-3v3',
  trash: 'M4 6h16M9 6V3h6v3M6 6l1 15h10l1-15m-8 4v7m4-7v7',
  pin: 'M7 3h10l-1 8 3 4H5l3-4Zm5 12v6',
  calendar: 'M4 5h16v16H4zM8 3v4m8-4v4M4 10h16',
  cube: 'm12 2 9 5v10l-9 5-9-5V7ZM3 7l9 5 9-5m-9 5v10',
  chat: 'M20 15a3 3 0 0 1-3 3H9l-6 3V6a3 3 0 0 1 3-3h11a3 3 0 0 1 3 3ZM8 9h7m-7 4h4',
  tool: 'M14 7l3 3 4-4a6 6 0 0 1-7 8L7 21a3 3 0 0 1-4-4l7-7a6 6 0 0 1 8-7Z',
}
export function I({ n, size = 17, stroke = 1.75, cl = '' }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width={stroke}
      stroke-linecap="round"
      stroke-linejoin="round"
      class={'ic ' + cl}
      aria-hidden="true"
    >
      <path d={paths[n] || paths.dot} />
    </svg>
  )
}
export function Logo({ size = 30 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 36 36" aria-hidden="true" class="logo">
      <g transform="rotate(-30 18 18)" fill="none" stroke-width="5.4" stroke-linecap="round">
        <path d="M18 18 C22 7 33 8 33 18 S22 29 18 18 S3 7 3 18 S14 29 18 18" stroke="var(--blue)" />
        <path d="M14 24 Q16 22.5 18 18 C21 10 26 9 30 12" stroke="var(--bluesky)" />
        <path d="M19.5 21 Q18.5 19.5 18 18" stroke="var(--blue)" />
      </g>
    </svg>
  )
}
export function ProjectMark({ id = '', size = 24 }) {
  const k = id.toLowerCase(),
    variant = k.includes('bot')
      ? 0
      : k.includes('loop')
      ? 1
      : k.includes('personal')
      ? 2
      : /des(gin|ign)/.test(k)
      ? 3
      : 4
  return (
    <span
      aria-hidden="true"
      class={'mark mark' + variant}
      style={{ width: size + 'px', height: size + 'px', borderRadius: Math.max(5, size * 0.27) + 'px' }}
    >
      <svg
        width={size * 0.75}
        height={size * 0.75}
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        stroke-width="2"
        stroke-linejoin="round"
        stroke-linecap="round"
      >
        {variant === 0 ? (
          <>
            <rect x="3" y="6" width="18" height="14" rx="5" fill="currentColor" stroke="none" />
            <path d="M12 3v3" />
            <path d="M9 12v2m6-2v2" stroke="white" stroke-width="2.6" />
          </>
        ) : variant === 1 ? (
          <path
            d="M12 12C16 1 26 12 19 16S10 6 5 8s-3 13 4 8l3-4"
            transform="rotate(-32 12 12)"
            stroke-width="3.1"
          />
        ) : variant === 2 ? (
          <>
            <path
              d="M13 20V9Q12.5 4 3 4v9q0 5 10 7ZM13 20v-6q.5-6 8-6v5q0 4-8 7"
              fill="currentColor"
              stroke="none"
            />
            <path d="M13 15Q10 10 7 9" stroke="white" stroke-width="1.5" />
          </>
        ) : variant === 3 ? (
          <>
            <path d="M12 2 22 12 12 22 2 12Z" stroke="none" fill="currentColor" />
            <path d="m8 12 4-4m0 8 4-4" stroke="white" />
          </>
        ) : (
          <path d={paths.cube} />
        )}
      </svg>
    </span>
  )
}
// An overflow menu appears only when the actual text no longer fits. Keep
// the selected tab in view even on deep links and after a window resize.
export function TabStrip({ label, cl = '', children }) {
  const bar = useRef(null)
  const [menu, set] = useState(null)
  const edges = () => {
    const list = bar.current
    if (!list) return
    list.toggleAttribute('data-cut-left', list.scrollLeft > 1)
    list.toggleAttribute('data-cut-right', list.scrollWidth - list.clientWidth - list.scrollLeft > 1)
  }
  useLayoutEffect(() => {
    const list = bar.current
    const nodes = [...list.children]
    const refresh = () => {
      if (!list.isConnected || !nodes.length) return
      const first = nodes[0].getBoundingClientRect(),
        last = nodes[nodes.length - 1].getBoundingClientRect()
      const hasMore = last.right - first.left > list.parentElement.clientWidth + 1
      const selected = nodes.findIndex((b) => b.getAttribute('aria-pressed') === 'true')
      const names = hasMore
        ? nodes.map((b) =>
            [...b.childNodes]
              .map((n) => n.textContent.trim())
              .filter(Boolean)
              .join(' ')
          )
        : []
      set((prev) =>
        !hasMore
          ? null
          : prev && selected === prev.selected && prev.names.join('|') === names.join('|')
          ? prev
          : { selected, names }
      )
      const active = nodes[selected]
      if (active) {
        const rect = active.getBoundingClientRect(),
          edge = list.getBoundingClientRect()
        if (rect.right > edge.right - 12) list.scrollLeft += rect.right - edge.right + 18
        else if (rect.left < edge.left + 12) list.scrollLeft -= edge.left - rect.left + 18
      }
      edges()
    }
    const watch = new ResizeObserver(refresh)
    watch.observe(list)
    for (const node of nodes) watch.observe(node)
    refresh()
    return () => watch.disconnect()
  }, [children])
  return (
    <div class="tab-zone">
      <div class={'tabs ' + cl} ref={bar} role="group" onScroll={edges} aria-label={label}>
        {children}
      </div>
      {menu && (
        <label class="tab-menu" title={'查看全部' + label}>
          <I n="down" size={16} />
          <select
            aria-label={'全部' + label}
            value={String(menu.selected)}
            onChange={(e) => {
              const choice = bar.current.children[Number(e.currentTarget.value)]
              choice?.click()
              choice?.focus({ preventScroll: true })
            }}
          >
            {menu.names.map((name, index) => (
              <option value={String(index)} key={index}>
                {name}
              </option>
            ))}
          </select>
        </label>
      )}
    </div>
  )
}
export function IconButton({ icon, label, onClick, size = 17, cl = '', ...rest }) {
  return (
    <button title={label} aria-label={label} class={'ib ' + cl} onClick={onClick} {...rest}>
      <I n={icon} size={size} />
    </button>
  )
}
export function Button({ icon, children, cl = '', ...p }) {
  return (
    <button class={'btn ' + cl} {...p}>
      {icon && <I n={icon} size={16} />}
      {children}
    </button>
  )
}
export function Segments({ values, value, onChange, label = '显示方式', cl = '', showNames = false }) {
  const change = (e, i) => {
    if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key) && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault()
      const j =
        e.key === 'Home'
          ? 0
          : e.key === 'End'
          ? values.length - 1
          : (i + values.length + (e.key === 'ArrowLeft' ? -1 : 1)) % values.length
      e.currentTarget.parentElement.children[j].focus()
      onChange(values[j][0])
    }
  }
  return (
    <div role="group" aria-label={label} class={'segments ' + cl}>
      {values.map(([v, name, icon], i) => (
        <button
          key={v}
          title={name}
          aria-label={name}
          aria-pressed={value === v}
          class={value === v ? 'selected' : ''}
          onClick={() => onChange(v)}
          onKeyDown={(e) => change(e, i)}
        >
          {icon ? (
            <>
              <I n={icon} size={16} />
              {showNames && <span>{name}</span>}
            </>
          ) : (
            name
          )}
        </button>
      ))}
    </div>
  )
}
export function Pill({ tone, icon, children }) {
  return (
    <span class={'pill ' + tone}>
      {icon && <I n={icon} size={14} stroke={2} />}
      {children}
    </span>
  )
}
export function Empty({ icon = 'inbox', title, desc, children }) {
  return (
    <section class="blank">
      <I n={icon} size={25} />
      <b>{title}</b>
      {desc && <p>{desc}</p>}
      {children}
    </section>
  )
}
export function Row({ name, sub, children }) {
  return (
    <div class="row">
      <div class="r-label">
        <strong>{name}</strong>
        {sub && <small>{sub}</small>}
      </div>
      <div class="r-val">{children}</div>
    </div>
  )
}
export function Note({ tone = '', children, icon = 'info' }) {
  return (
    <div class={'notice ' + tone}>
      <I n={icon} size={16} />
      <div>{children}</div>
    </div>
  )
}
export function ButtonSelect({ value, options, onChange, label = '', cl = '', icon, disabled = false }) {
  return (
    <label class={'selector ' + cl}>
      {icon && <I n={icon} size={16} />}
      <select
        disabled={disabled}
        aria-label={label}
        title={options.find(([v]) => v === value)?.[1]}
        value={value}
        onChange={(e) => onChange(e.currentTarget.value)}
      >
        {options.map(([v, title]) => (
          <option key={v} value={v}>
            {title}
          </option>
        ))}
      </select>
      <I n="down" size={14} />
    </label>
  )
}
// Keep the active row visible. Native buttons still handle Tab, Enter and Space.
export function moveRow(e, selector, activate = false) {
  if (
    e.isComposing ||
    e.keyCode === 229 ||
    e.metaKey ||
    e.ctrlKey ||
    e.altKey ||
    e.shiftKey ||
    !['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(e.key)
  )
    return
  const items = [...e.currentTarget.querySelectorAll(selector)],
    at = items.indexOf(e.target)
  if (at === -1 || !items.length) return
  const pos =
    e.key === 'Home'
      ? 0
      : e.key === 'End'
      ? items.length - 1
      : Math.max(0, Math.min(items.length - 1, at + (e.key === 'ArrowUp' ? -1 : 1)))
  e.preventDefault()
  const next = items[pos]
  next.focus({ preventScroll: true })
  next.scrollIntoView({ block: 'nearest', inline: 'nearest' })
  if (activate) next.click()
}
export function Dialog({ children, close, label, trigger, drawer = false, cl = '' }) {
  const ref = useRef(null)
  useLayoutEffect(() => {
    const el = ref.current,
      prev = trigger || document.activeElement
    el.showModal()
    ;(
      el.querySelector('[data-first]:not(:disabled)') ||
      el.querySelector('button:enabled,input:enabled') ||
      el
    ).focus({ preventScroll: true })
    return () => {
      el.close()
      if (prev?.isConnected) prev.focus({ preventScroll: true })
    }
  }, [])
  return (
    <dialog
      ref={ref}
      class={(drawer ? 'drawer ' : 'modal ') + cl}
      aria-label={label}
      onCancel={(e) => {
        e.preventDefault()
        close()
      }}
      onClick={(e) => {
        if (e.target === ref.current) {
          const r = ref.current.getBoundingClientRect()
          if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) close()
        }
      }}
    >
      {children}
    </dialog>
  )
}
export function DialogTitle({ label, close, children }) {
  return (
    <header class="dialog-title">
      <b>{label}</b>
      {children}
      <IconButton icon="x" label="关闭" onClick={close} size={19} />
    </header>
  )
}
export function Code({ text, caption = '', children }) {
  const [copied, set] = useState(false),
    r = useRef(null)
  async function copy() {
    try {
      await navigator.clipboard.writeText(text)
      set(true)
    } catch {
      const sel = window.getSelection(),
        range = document.createRange()
      range.selectNodeContents(r.current)
      sel.removeAllRanges()
      sel.addRange(range)
      try {
        set(document.execCommand('copy') || 'failed')
      } catch {
        set('failed')
      }
    }
    setTimeout(() => set(false), 2400)
  }
  return (
    <div class="code">
      {caption && <small>{caption}</small>}
      <button onClick={copy} class="btn ghost sm">
        <I n={copied === true ? 'check' : 'copy'} size={14} />
        <span aria-live="polite">{copied === 'failed' ? '请手动复制' : copied ? '已复制' : '复制'}</span>
      </button>
      <pre ref={r}>{children || text}</pre>
    </div>
  )
}

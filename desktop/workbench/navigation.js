// Only store return paths inside this tab. No repository identifiers, query
// strings or drawer state are appended to the URL or saved to browser history.
const maxDepth = 12

export function nextFrame(frame, saved = null, values = {}) {
  const trail = saved ? [...frame.trail.slice(1 - maxDepth), { ...saved, values: frame.values }] : []
  return { serial: frame.serial + 1, values, trail }
}
export function priorFrame(frame) {
  const saved = frame.trail.at(-1)
  if (!saved) return null
  return {
    ...saved,
    frame: { serial: frame.serial + 1, values: saved.values, trail: frame.trail.slice(0, -1) },
  }
}
export function sameSection(page, opts, values) {
  if (page === 'repos') return { opts: { panel: values['project-panel'] || opts.panel } }
  if (page === 'inbox') return { opts: { filter: values.filter || '全部' } }
  if (page === 'issues') return { opts: { filter: opts.filter }, values: { mode: values.mode || 'list' } }
  if (page === 'settings') {
    // Keep the lens, never the previous repository, selection, query or document.
    const { tab } = opts
    const emphasis = {
      确认与流程: values['process-key'],
      并发与巡检: values['patrol-field'],
      群跟进: values['follow-field'],
      工程与轨道: values['registry-field'],
      角色模型: values.role ? 'models.' + values.role : undefined,
    }
    const viewKeys = {
      提示词: ['hint-project'],
      文件与覆盖: ['file-mode-project'],
      角色模型: ['role-group', 'model-picked'],
    }
    const kept = Object.fromEntries(
      (viewKeys[tab] || []).filter((k) => Object.hasOwn(values, k)).map((k) => [k, values[k]])
    )
    return {
      opts: {
        tab,
        highlight: emphasis[tab] || opts.highlight,
        compare: opts.compare,
        tier: values['route-tier'] ?? opts.tier,
        hint: tab === '提示词' && ['mix', 'local', 'team'].includes(opts.hint) ? opts.hint : undefined,
        raw: tab === '文件与覆盖' && opts.raw && !opts.readTerm && opts.expandFile !== '个人',
      },
      values: kept,
    }
  }
  if (page === 'runtime') return { opts: { tab: values.tab } }
  if (page === 'retro') return { opts: { result: values.result }, values: { tab: values.tab || '待盘点' } }
  if (page === 'tools') return { opts: { category: values.category } }
  return { opts: {} }
}

const controls = 'button, a[href], input, select, textarea'
const strips = '.kanban, .matrixWrap, .tabs, .step-rail'
export function captureFocus(root) {
  const active = root.ownerDocument.activeElement
  const index = Array.from(root.querySelectorAll(controls)).indexOf(active)
  return index < 0 ? null : [index, active.getAttribute('aria-label') || active.textContent]
}
export function restoreFocus(root, focus) {
  if (!focus) return false
  const items = Array.from(root.querySelectorAll(controls))
  const matches = (el) => el && (el.getAttribute('aria-label') || el.textContent) === focus[1]
  let item = items[focus[0]]
  // The overflow menu is mounted after the tab bar has been measured.
  if (!matches(item)) {
    const alternatives = items.filter(matches)
    if (!focus[1] || alternatives.length !== 1) return false
    item = alternatives[0]
  }
  if (item.disabled) return false
  item.focus({ preventScroll: true })
  return true
}
export function capturePosition(root, previousFocus) {
  return {
    y: root.scrollTop,
    x: Array.from(root.querySelectorAll(strips), (e) => e.scrollLeft),
    focus: previousFocus || captureFocus(root.querySelector('.canvas')),
  }
}
export function restorePosition(root, position, focus) {
  root.scrollTop = position.y
  root.querySelectorAll(strips).forEach((el, i) => {
    el.scrollLeft = position.x[i] || 0
  })
  if (focus && !restoreFocus(root.querySelector('.canvas'), position.focus)) {
    root.querySelector('h1')?.focus({ preventScroll: true })
  }
}

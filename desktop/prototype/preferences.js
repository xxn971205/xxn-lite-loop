import { listOf } from './model.js'

export const sameValue = (a, b) =>
  Array.isArray(a) || Array.isArray(b) ? JSON.stringify(a) === JSON.stringify(b) : Object.is(a, b)
// present is true for an explicit key, false if absent, null if not observed.
export function layerValue(p, f, layer, src, original) {
  if (layer === '个人' && src === '工程') {
    const conflict = p.config.overrides?.[f.key]
    if (conflict) return { value: conflict.personal, present: true }
    const declared = p.config.personalKeys
    const present = Array.isArray(declared) ? declared.includes(f.key) : null
    return { value: present ? original : undefined, present }
  }
  return {
    value: f.kind === 'model' ? (original?.candidates || []).map((c) => ({ ...c })) : original,
    present: src === '未核实' ? null : layer === src,
  }
}

// File views show saved values, including personal values hidden by this repo.
export function fileEntry(p, f, layer, src, original) {
  if (!p.config.ok || f.prop || !['工程', '个人'].includes(src)) return null
  if (src === layer) return { value: original, note: '' }
  if (layer !== '个人' || src !== '工程') return null
  const before = layerValue(p, f, layer, src, original)
  if (!before.present) return null
  return { value: before.value, note: sameValue(before.value, original) ? '工程同值' : '工程覆盖' }
}

// One optional project file can contain several explicit keys but no conflicts.
export function preferenceSummary(p) {
  const c = p.config
  if (!c.ok) return { label: '配置需核查', layer: null }
  const origins = Object.values(c.sources)
  const count = origins.filter((v) => v === '工程').length
  if (count > 0) return { label: '工程偏好 ' + count + ' 项', layer: '工程' }
  if (c.files?.工程 === '已加载') return { label: '工程文件已加载', layer: '工程' }
  if (c.files?.工程 !== '未配置' || origins.includes('未核实')) return { label: '来源待核实', layer: null }
  if (origins.includes('个人') || Object.values(c.models).some((m) => m.source === '个人'))
    return { label: '沿用个人偏好', layer: '个人' }
  if (c.files?.个人 === '已加载') return { label: '个人文件已加载', layer: '个人' }
  if (c.files?.个人 !== '未配置' || !origins.length) return { label: '来源待核实', layer: null }
  return { label: '内置默认', layer: '内置' }
}

export function draftValue(f, input, initial, previous, remove, explicit) {
  const value =
    f.kind === 'texts' && Array.isArray(input)
      ? input.map((s) => s.trim())
      : f.kind === 'number' && input != null
      ? input === ''
        ? NaN
        : Number(input)
      : input
  const before = previous ? previous.value : initial.value
  const pin = explicit && initial.present === false && !previous
  const same = sameValue
  const dirty = remove !== Boolean(previous?.remove) || (!remove && (pin || !same(value, before)))
  const revert = Boolean(previous && !remove && initial.present === true && same(value, initial.value))
  return { value, dirty, revert }
}

export function previewFiles(edits) {
  const grouped = new Map()
  for (const [k, d] of listOf(edits)) {
    if (!grouped.has(d.file)) grouped.set(d.file, { file: d.file, entries: [], removals: [], updates: [] })
    const file = grouped.get(d.file)
    file.entries.push([k, d])
    if (d.remove) file.removals.push(d.key)
    else file.updates.push(d)
  }
  return [...grouped.values()]
}

export function modelList(input) {
  if (Array.isArray(input))
    return input.map((c) => ({
      model: String(c.model || '').trim(),
      ...(c.use?.trim() ? { use: c.use.trim() } : {}),
    }))
  return String(input || '')
    .split('\n')
    .map((s) => s.trim())
    .filter(Boolean)
    .map((s) => {
      const [name, ...usage] = s.split('|')
      return { model: name.trim(), ...(usage.join('|').trim() ? { use: usage.join('|').trim() } : {}) }
    })
}
function yamlOf(list) {
  const groups = {},
    root = []
  list.forEach((d) => {
    const [k, sub] = d.key.split('.')
    const leaf =
      d.kind === 'model'
        ? '\n' +
          modelList(d.value)
            .map(
              (m) =>
                '    - model: ' +
                JSON.stringify(m.model) +
                (m.use ? '\n      use: ' + JSON.stringify(m.use) : '')
            )
            .join('\n')
        : ' ' + JSON.stringify(d.value)
    if (!sub) root.push(k + ':' + leaf)
    else (groups[k] ||= []).push('  ' + sub + ':' + leaf)
  })
  return [...root, ...listOf(groups).map(([k, lines]) => k + ':\n' + lines.join('\n'))].join('\n')
}
export function serial(list) {
  if (!list.length) return ''
  if (list[0].layer !== '登记') return yamlOf(list)
  const byRepo = Object.create(null)
  for (const d of list) (byRepo[d.id] ||= {})[d.key] = d.value
  return JSON.stringify({ repos_config: byRepo }, null, 2)
}

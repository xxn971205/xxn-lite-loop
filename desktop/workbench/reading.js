// Text stays text. Rendering never executes HTML, follows links or loads attachments.
export function sections(text) {
  const lines = String(text || '')
    .replace(/\r\n?/g, '\n')
    .split('\n')
  const headings = []
  let fence = null
  for (const [i, line] of lines.entries()) {
    const code = /^ {0,3}(`{3,}|~{3,})/.exec(line)
    if (code) {
      if (!fence) fence = code[1]
      else if (
        code[1][0] === fence[0] &&
        code[1].length >= fence.length &&
        !line.slice(code[0].length).trim()
      )
        fence = null
      continue
    }
    if (fence) continue
    const match = /^ {0,3}(#{1,6})[ \t]+(.+?)\s*$/.exec(line)
    if (match)
      headings.push({
        i,
        level: match[1].length,
        title: match[2]
          .replace(/\s+#+$/, '')
          .replace(/\*\*|`/g, '')
          .trim(),
      })
  }
  const front = headings.filter((h) => h.level <= 2)
  const chosen = front.length >= 2 ? front : headings.filter((h) => h.level <= 3)
  if (!chosen.length || chosen[0].i !== 0)
    chosen.unshift({ i: 0, level: 0, title: chosen.length ? '前言' : '正文' })
  return chosen
    .map((s, k) => {
      const end = chosen[k + 1]?.i ?? lines.length
      return {
        ...s,
        source: lines.slice(s.i, end).join('\n'),
        lines: lines.slice(s.i + Number(!!s.level), end),
      }
    })
    .filter((s) => s.source.trim())
}
const cells = (txt) =>
  txt
    .trim()
    .replace(/^\||\|$/g, '')
    .split(/(?<!\\)\|/)
    .map((s) => s.replaceAll('\\|', '|').trim())
const listLine = /^(\s*)([-+*]|\d+[.)])\s+(.+)$/
const fenceLine = /^ {0,3}(`{3,}|~{3,})(.*)$/
export function blocks(lines) {
  const out = []
  let i = 0
  while (i < lines.length) {
    let row = lines[i++],
      m
    if (!row.trim()) continue
    if ((m = fenceLine.exec(row))) {
      const start = m[1],
        code = []
      while (i < lines.length) {
        const line = lines[i++],
          end = fenceLine.exec(line)
        if (end && end[1][0] === start[0] && end[1].length >= start.length && !end[2].trim()) break
        code.push(line)
      }
      out.push({ kind: 'code', text: code.join('\n') })
    } else if (
      row.includes('|') &&
      lines[i]?.includes('|') &&
      cells(lines[i]).every((c) => /^:?-{2,}:?$/.test(c))
    ) {
      const rows = []
      i++
      while (i < lines.length && lines[i].includes('|')) rows.push(cells(lines[i++]))
      out.push({ kind: 'table', head: cells(row), rows })
    } else if ((m = listLine.exec(row))) {
      const indent = m[1].length,
        order = /^\d/.test(m[2])
      const vals = [m]
      while (i < lines.length) {
        const next = listLine.exec(lines[i])
        if (!next || /^\d/.test(next[2]) !== order) break
        vals.push(next)
        i++
      }
      out.push({
        kind: 'list',
        order,
        items: vals.map((v) => ({ indent: Math.max(0, v[1].length - indent), label: v[2], text: v[3] })),
      })
    } else if ((m = /^ {0,3}#{1,6}\s+(.+)$/.exec(row))) out.push({ kind: 'heading', text: m[1] })
    else if (/^ {0,3}[-*_]{3,}\s*$/.test(row)) out.push({ kind: 'rule' })
    else if ((m = /^\s*>\s?(.*)$/.exec(row))) out.push({ kind: 'quote', text: m[1] })
    else out.push({ kind: 'para', text: row })
  }
  return out
}
export const lineTime = (at) => (at ? String(at).slice(0, 10).replace(/-/g, '/') : null)
export const hasText = (file) => !!file?.text?.trim()
export const snippets = (file) =>
  file?.text
    ?.split('\n')
    .map((t) => t.trim())
    .find((s) => s && !s.startsWith('#'))
    ?.replace(/^[-*] /, '')
    .slice(0, 80) || ''
export function availableDocs(data, p) {
  return [
    {
      id: 'team',
      title: '团队提示',
      short: '团队',
      file: p?.library?.team,
      scope: '仓库共享',
      note: '跟随工程。其他人取得这份文件后也能加载。',
    },
    {
      id: 'local',
      title: '本机分仓提示',
      short: '本机分仓',
      file: p?.library?.local,
      scope: '本机 · 当前仓',
      note: '只补充本机这个检出。通常不随仓库共享。',
    },
    {
      id: 'personal',
      title: '个人提示',
      short: '个人',
      file: data.library?.hints,
      scope: '本机 · 各工程',
      note: '本机所有使用这份个人目录的工程共用。',
    },
  ]
}
export const checkedVersion = (design) =>
  !!(design?.state === 'matched' && design.text && design.version != null && design.hash)
export const baselineLabel = (design) =>
  design?.baseline_established === true
    ? '已建立基准'
    : design?.baseline_established === false
    ? '尚未建立基准'
    : '基准未核实'
export function designStatus(i) {
  if (i.design?.text)
    return (
      '设计' + (i.design.version != null ? ' v' + i.design.version : '') + ' · ' + baselineLabel(i.design)
    )
  if (i.design?.state === 'different') return '正文与记录版本不一致'
  if (i.design) return '设计 v' + (i.design.version ?? '—') + ' · 未采集正文'
  return '尚未记录设计'
}

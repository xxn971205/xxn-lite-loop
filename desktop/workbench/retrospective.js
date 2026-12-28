import { later, short } from '../prototype/model.js'
export const reviewTabs = ['待盘点', '摩擦记录', '复盘报告', '改进跟踪', '交付记录', '增量与脱敏']
export const noteDimensions = ['工程/引擎', '流程/方法论', '个人/配置']
export const noteStates = ['待梳理', '拟转单', '拟标记已处理', '拟不处理']
const byNumber = (a, b) => b.number - a.number
export const withHistory = (data) => data.status.filter?.include_ended === true
const idOf = (ref) => String(ref).split('#')[0]?.toLowerCase()
const inScope = (refs, set) => refs?.some((ref) => set.has(idOf(ref)))
const same = (a, b) => a.toLowerCase() === b.toLowerCase()
export const lookupRef = (data, ref) => data.status.issues.find((i) => same(i.issue, ref))
export const retroFiles = data => data.retro || data.library
export const reportsFor = (data, i) =>
  !i ? [] : (retroFiles(data)?.reports || []).filter((r) => r.refs.some((ref) => same(ref, i.issue)))
export function reportScope(a, report) {
  const repos = new Set(a.view.repos.map((p) => p.id.toLowerCase()))
  const here = [],
    other = []
  for (const ref of report.refs) (a.scope === '*' || repos.has(idOf(ref)) ? here : other).push(ref)
  return { here, other }
}
export function historyView(a) {
  const { view, data } = a
  const gaps = new Set([...view.offline, ...view.missing, ...view.uncovered])
  const complete = view.repos.length - gaps.size
  const ended = view.issues.filter(later)
  const mode = !withHistory(data)
    ? 'unread'
    : !gaps.size
    ? 'ready'
    : complete || ended.length
    ? 'partial'
    : 'unknown'
  return { mode, ended, complete }
}
export function reportsIn(a) {
  const all = retroFiles(a.data)?.reports || []
  if (a.scope === '*') return all
  const repos = new Set(a.view.repos.map((r) => r.id.toLowerCase()))
  return all.filter((row) => inScope(row.refs, repos))
}
export const progressFor = (item) =>
  item.verified
    ? '已验证'
    : item.delivered
    ? '已交付'
    : item.bundle
    ? '已成包'
    : item.targetRef
    ? '已转单'
    : item.confirmed
    ? '已采纳'
    : item.method === 'none'
    ? '建议不改'
    : '待核实'
export const ideaKey = (report, item) => (report.plan_sha256 || report.plan) + '|' + item.id
export function allIdeas(a) {
  return reportsIn(a).flatMap((report) =>
    report.items.map((item) => ({
      ...item,
      key: ideaKey(report, item),
      report,
      progress: progressFor(item),
    }))
  )
}
export function notesIn(a) {
  const rows = retroFiles(a.data)?.notes?.rows || []
  const extras = a.notes || []
  const edits = extras.filter((e) => e.patch)
  const all = extras
    .filter((e) => !e.patch)
    .concat(
      rows.map((r) => {
        const patch = edits.find((d) => d.id === r.id)
        return { ...r, state: patch?.state || '待梳理', reason: patch?.reason, changed: !!patch }
      })
    )
  const set = new Set(a.view.repos.map((p) => p.id.toLowerCase()))
  const scoped =
    a.scope === '*' ? all : all.filter((row) => inScope(row.refs, set) || set.has(row.repo?.toLowerCase()))
  return {
    all,
    scoped,
    available: !!retroFiles(a.data)?.notes && retroFiles(a.data).notes.file?.state !== '不可读',
    unbound: all.filter((row) => !row.refs?.length && !row.repo).length,
  }
}
export function waterRows(data, repos = data.repos) {
  const skip = new Set(data.status.offline_skipped_repos)
  const missing = new Set([...(data.uncoveredRepos || []), ...data.status.incomplete_repos])
  const history = withHistory(data)
  return repos
    .map((repo) => {
      const facts = repo.inventory
      const known = facts ? facts.known : data.library?.marksKnown === true
      const at = repo.mark,
        low = at?.pending || [],
        high = at?.high ?? 0
      const reason = skip.has(repo.id)
        ? '离线跳过'
        : (data.uncoveredRepos || []).includes(repo.id)
        ? '未配置账号'
        : missing.has(repo.id)
        ? '工程未查全'
        : !history
        ? '未读取历史'
        : !known
        ? '水位未核实'
        : ''
      const records = data.status.issues.filter((i) => i.repo === repo.id)
      const ended = records.filter(later).sort(byNumber)
      const late = ended.filter(i => (facts ? facts.late_closed : low)?.includes(i.number))
      const after = ended.filter(i => facts
        ? (at ? facts.newly_ended : facts.first_inventory)?.includes(i.number)
        : i.number > high)
      const outstanding = low.filter((n) => records.some((i) => i.number === n && !later(i)))
      const unknown = facts?.unobserved_pending || low.filter((n) => !records.some((i) => i.number === n))
      const selected = reason ? [] : [...late, ...after]
      const proposal = facts ? facts.suggested_watermark?.high_water_issue ?? null
        : !reason && ended.length ? Math.max(high, ended[0].number) : null
      const leave = facts ? facts.suggested_watermark?.pending_issues || [] : proposal
        ? records
            .filter((i) => !later(i) && i.number < proposal)
            .map((i) => i.number)
            .sort((a, b) => a - b)
        : []
      const quantity = reason ? null : selected.length
      return {
        repo,
        reason,
        at,
        known,
        high,
        low,
        late,
        after,
        ended,
        selected,
        quantity,
        proposal,
        outstanding,
        unknown,
        leave,
        label:
          reason ||
          (unknown.length
            ? '低号待核对'
            : !quantity
            ? '无新增'
            : !at
            ? '首次盘点'
            : late.length
            ? '含低号补结'
            : '有新增'),
      }
    })
    .sort((u, v) => (v.quantity ?? -1) - (u.quantity ?? -1))
}
export function reviewBreakdown({ total, first, increment, missing, unseen, low }) {
  if (total == null) return '历史或水位缺失'
  return [
    '新增 ' + (increment - low),
    low ? '补结 ' + low : '',
    first ? '首次 ' + first : '',
    missing ? missing + ' 个工程未计入' : '',
    unseen ? unseen + ' 条低号待核对' : '',
  ]
    .filter(Boolean)
    .join(' · ')
}

export function reviewSummary(data, repos = data.repos) {
  const rows = waterRows(data, repos)
  const seen = rows.filter((r) => !r.reason)
  const count = seen.reduce((n, r) => n + r.quantity, 0)
  const first = seen.reduce((n, r) => n + (r.at ? 0 : r.quantity), 0)
  const low = seen.reduce((n, r) => n + r.late.length, 0)
  return {
    rows,
    total: seen.length ? count : null,
    first,
    low,
    increment: count - first,
    missing: rows.length - seen.length,
    affected: rows.filter((r) => r.quantity > 0).length,
    unseen: seen.reduce((n, r) => n + r.unknown.length, 0),
  }
}
export const issueReview = (data, i) => {
  if (i.lifecycle === '复盘中') return '正在复盘'
  if (i.review?.result) return '有单项结论'
  if (i.plan?.retro === false) return '未安排单项复盘'
  if (i.plan?.retro === true) return '已安排 · 结果待核实'
  return '单项复盘待核实'
}
export const reviewOf = (data, i) => {
  const p = data.repos.find((r) => r.id === i.repo)
  if (!p) return '工程未登记'
  const r = waterRows(data, [p])[0]
  if (r.reason) return r.reason
  if (!later(i)) return r.low.includes(i.number) ? '已保留的在途低号' : '在途'
  if (r.late.some(row => row.issue === i.issue)) return '低号补结'
  if (!r.at) return '首次盘点'
  return i.number > r.high ? '水位后结单' : '水位范围内'
}
export const plainTitle = (text, max = 45) => {
  const line = String(text || '')
    .replace(/\s+/g, ' ')
    .trim()
    .split(/[。\n]/)[0]
  return line.length > max ? line.slice(0, max) + '…' : line
}
export function shortRef(ref) {
  const [path, n] = ref.split('#')
  return short(path) + (n ? ' #' + n : '')
}
export function reviewOutline(a, summary) {
  const lines = [
    '# 跨需求盘点清单',
    '',
    summary.total == null
      ? '缺少完整历史或水位，需先核实。'
      : `已查到 ${summary.total} 条候选，涉及 ${summary.affected} 个工程。`,
  ]
  for (const r of summary.rows) {
    lines.push('', '## ' + r.repo.id)
    if (r.reason) {
      lines.push('待核实 · ' + r.reason)
      if (r.unknown.length) lines.push('未查到上次保留的低号　' + r.unknown.map(n => '#' + n).join('、'))
      continue
    }
    lines.push(
      r.at ? '上次盘点到 #' + r.high : '首次盘点，尚无水位',
      ...r.selected.map(
        (i) => '- ' + (r.late.includes(i) ? '低号补结 · ' : '') + '#' + i.number + ' ' + i.title
      )
    )
    if (!r.quantity) lines.push('本次未发现新增结单。')
    if (r.leave.length) lines.push('仍在途，注意保留　' + r.leave.map((n) => '#' + n).join('、'))
    if (r.unknown.length) lines.push('未查到上次保留的低号　' + r.unknown.map((n) => '#' + n).join('、'))
  }
  lines.push('', '待核实单项复盘证据、摩擦记录和改进结果。此清单不会推进水位。')
  return lines.join('\n')
}

export function draftFor(source, item, repos) {
  const report = source === 'idea'
  const refs = (report ? item.report.refs : item.refs) || []
  const owners = new Set(refs.map(idOf))
  if (!report && item.repo) owners.add(item.repo.toLowerCase())
  // The scope in the header alone is never evidence of ownership.
  // A report can cover many source projects and propose a different target.
  const repo = report || owners.size !== 1 ? '' : repos.find((p) => owners.has(p.id.toLowerCase()))?.id || ''
  const text = report ? item.proposal : item.text || item.raw
  const caption = report
    ? '来自复盘 · ' + item.report.title + ' / ' + item.id
    : '来自摩擦记录 · ' + (item.draft ? '本窗口草稿' : item.id)
  const content = report
    ? [text, item.evidence?.length && '依据\n' + item.evidence.join('\n')]
    : [text, refs.length && '关联需求 ' + refs.join('、')]
  return {
    repo,
    from: source + '|' + (report ? item.key : item.id),
    caption,
    title: plainTitle((report ? item.title : '') || text || '', 85),
    goal: content.filter(Boolean).join('\n\n'),
  }
}

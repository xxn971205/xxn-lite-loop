const { execFile } = require('node:child_process')
const { access, constants, stat } = require('node:fs/promises')
const { homedir } = require('node:os')
const { delimiter, dirname, isAbsolute, join } = require('node:path')
const { promisify } = require('node:util')
const { validate } = require('./contract.cjs')

const { attachConfiguration, originals, sameSnapshot } = require('./config.cjs')
const run = promisify(execFile)
const windows = process.platform === 'win32'
const filename = windows ? 'loop.exe' : 'loop'
const flags = ['--schema', 'desktop.v1', '--json']
const text = value => typeof value === 'string' && value.length > 0

function validateObservation(obs, issues) {
  const count = n => Number.isSafeInteger(n) && n >= 0
  const { host, main, follow, occupied, limits, models, patrol_interval_minutes } = obs
  if (!text(obs.personal_path) || !host || ![host.trusted, host.expired, host.fresh_for_stop].every(v => typeof v === 'boolean') ||
      !(host.trusted ? count(host.unassigned) : host.unassigned === null) ||
      !(host.updated_at === null || text(host.updated_at)) || !count(patrol_interval_minutes) ||
      !Object.values(obs.group_used).every(count) || !count(main) || !count(follow) || !Array.isArray(occupied) || occupied.length !== main + follow ||
      !occupied.every(s => issues.has(s.issue) && text(s.unit) && count(s.attempt) &&
        typeof s.host_only === 'boolean' && Array.isArray(s.buckets) && s.buckets.every(text)) ||
      !['max_mainline_sessions', 'max_group_mainline_sessions', 'max_follow_sessions'].every(
        k => limits[k] === null || (count(limits[k]) && limits[k] > 0)) ||
      !Object.values(models).every(m => text(m.source) && Array.isArray(m.candidates) &&
        m.count === m.candidates.length && m.candidates.every(c => text(c.model) && (!c.use || text(c.use))))) {
    throw Error('Invalid desktop observation')
  }
}

function toWorkbench(status, version, registry, history = false) {
  const { issues, incomplete_repos: missing, offline_skipped_repos: offline = [] } = status
  if (status.schema_version !== 1 || !text(status.owner) || !status.summary ||
      status.filter?.include_ended !== history || !Array.isArray(issues) ||
      ![missing, offline].every(list => Array.isArray(list) && list.every(text))) {
    throw Error('Invalid status.v1')
  }
  const groups = registry?.groups ?? {}
  const ids = new Set([...issues.map(i => i.repo), ...missing, ...offline])
  const names = new Map()
  for (const id of ids) {
    if (!text(id)) throw Error('Invalid repository')
    if (!names.has(id.toLowerCase())) names.set(id.toLowerCase(), id)
  }
  const rows = registry ? registry.repos : Array.from(names.values(), id => ({ id }))
  if (registry && (registry.schema !== 'desktop.v1' || registry.engine_version !== version ||
      !/^[a-f0-9]{64}$/.test(registry.identity) || !Array.isArray(rows) ||
      !registry.groups || Array.isArray(groups) || typeof groups !== 'object')) throw Error('Invalid desktop.v1')
  const byId = new Map()
  const repos = rows.map(row => {
    const { id, host, forge, owner, path, bound, binding, setup, registration, coverage } = row
    if (!text(id) || byId.has(id.toLowerCase())) throw Error('Invalid repository')
    if (registry && (!text(host) || !['github', 'gitlab'].includes(forge) ||
        (!text(owner) && !['missing_owner', 'slug_collision'].includes(coverage)) ||
        !['complete', 'offline', 'incomplete', 'missing_owner', 'denied', 'slug_collision'].includes(coverage) ||
        !registration || typeof registration !== 'object' || Array.isArray(registration) ||
        !['bound', 'unbound', 'mismatch', 'unknown', 'slug_collision'].includes(binding) ||
        (bound !== null && typeof bound !== 'boolean') || (setup !== null && !text(setup)) ||
        (path !== null && !text(path)) ||
        (coverage === 'complete' && (missing.includes(id) || offline.includes(id))))) throw Error('Invalid coverage')
    const p = {
      id, host, forge, owner, path, bound, binding, setup, registration, coverage, groups: [], tracks: {},
      config: { ok: false, effective: {}, sources: {}, models: {}, files: {}, overrides: {} },
    }
    const inventory = registry?.inventory?.[id]
    if (inventory) {
      p.inventory = inventory
      const mark = inventory.mark
      if (mark) p.mark = { high: mark.high_water_issue, pending: mark.pending_issues, at: mark.updated_at }
    }
    byId.set(id.toLowerCase(), p)
    return p
  })
  for (const [group, members] of Object.entries(groups)) {
    if (!Array.isArray(members)) throw Error('Invalid group')
    for (const id of members) byId.get(id.toLowerCase()).groups.push(group)
  }
  if ([...ids].some(id => !byId.has(id.toLowerCase()))) throw Error('Unknown repository')
  const unique = new Map()
  for (const i of issues) {
    const p = byId.get(i.repo.toLowerCase())
    const issue = p.id + '#' + i.number
    if (!Number.isSafeInteger(i.number) || i.number <= 0 || i.issue.toLowerCase() !== issue.toLowerCase() ||
        typeof i.title !== 'string' || !text(i.lifecycle) || (!history && i.lifecycle === '已结束') ||
        ['missing_owner', 'slug_collision', 'offline'].includes(p.coverage)) throw Error('Invalid issue')
    const context = registry?.decisions?.[i.issue]
    const row = { ...i, repo: p.id, issue }
    const follow = registry?.follow?.[i.issue]
    if (follow) row.follow = follow
    const review = registry?.reviews?.[i.issue]
    if (review?.result === '完成' && /^receipt:6#[1-9]\d*$/.test(review.key)) row.review = review
    if (context) {
      const questions = new Map(context.asks.map(q => [q.key, q]))
      row.unanswered_asks = i.unanswered_asks.map(q => ({ ...q, ...questions.get(q.key) }))
      row.targets = context.targets
      row.conflict_repo = context.conflict_repo
      row.conflict_files = context.conflict_files
      if (row.conflict_repo && !row.unanswered_asks.some(q => q.topic === '主干合并冲突')) {
        row.blocked = true
        row.blockers = [{ kind: 'mainline_conflict', summary: '主干合并冲突 · ' + row.conflict_repo }, ...i.blockers]
      }
    }
    unique.set(issue, row)
  }
  if (registry?.observation) validateObservation(registry.observation, unique)
  const canonical = list => list.map(id => byId.get(id.toLowerCase()).id)
  const inState = (...states) => repos.filter(p => states.includes(p.coverage)).map(p => p.id)
  const data = {
    observation: registry?.observation, personalPath: registry?.observation?.personal_path,
    version, identity: registry?.identity, capturedAt: new Date().toISOString(), groups, warnings: [], repos,
    uncoveredRepos: inState('missing_owner'),
    status: { ...status, issues: [...unique.values()],
      incomplete_repos: registry ? inState('incomplete', 'slug_collision', 'denied') : canonical(missing),
      offline_skipped_repos: registry ? inState('offline') : canonical(offline) },
  }
  return registry?.configuration ? attachConfiguration(data, registry.configuration) : data
}

async function readRetro(file, data, signal) {
  const args = ['desktop', 'retro-reports', ...flags, '--identity', data.identity, '--include-content']
  const { stdout } = await run(file, args, { ...options(file, signal), timeout: 60000, maxBuffer: 32 * 1024 * 1024 })
  const { schema, engine_version, identity, notes, reports, reportInventory } = JSON.parse(stdout)
  if (schema !== 'desktop.v1' || engine_version !== data.version || identity !== data.identity ||
      !Array.isArray(notes?.rows) || !notes.file || !Array.isArray(reports) ||
      !reports.every(r => text(r.plan_id) && /^[a-f0-9]{64}$/.test(r.plan_sha256) &&
        Array.isArray(r.refs) && r.refs.every(text) && text(r.file?.text) && Array.isArray(r.items))) return null
  return { notes, reportInventory, reports: reports.map(r => ({
    ...r, plan: r.plan_sha256, title: r.title + ' · ' + r.plan_sha256.slice(0, 8),
  })) }
}

async function readConfig(file, data, signal) {
  const { stdout } = await run(file, ['desktop', 'config-read', ...flags],
    { ...options(file, signal), timeout: 60000, maxBuffer: 32 * 1024 * 1024 })
  return originals(data, JSON.parse(stdout))
}

async function previewConfig(file, data, edits, signal) {
  const task = run(file, ['desktop', 'config-preview', ...flags],
    { ...options(file, signal), timeout: 60000, maxBuffer: 32 * 1024 * 1024 })
  task.child.stdin.on('error', () => {})
  task.child.stdin.end(JSON.stringify({ edits }))
  try {
    const reply = JSON.parse((await task).stdout)
    if (!sameSnapshot(data, reply)) return { error: '配置已变化，请刷新后重新试算。' }
    if (edits[0]?.layer === 'registration') {
      const repo = edits[0].repo
      const impact = reply.repos.find(row => row.id === repo)?.registration.impact
      if (reply.registration_repo !== repo || !edits.every(e => e.repo === repo && impact?.[e.key]))
        return { error: '无法核实登记目标与变更，请刷新后重试。' }
      return { token: reply.preview_id, impact }
    }
    return { token: reply.preview_id, models: reply.personal.models, repos: reply.repos.map(row => row.config) }
  } catch (err) {
    if (err.code === 1 && err.stderr?.startsWith('ERROR: ')) return { error: err.stderr.slice(7).trim() }
    throw err
  }
}

function candidates() {
  const dirs = (process.env.PATH || '').split(delimiter).filter(isAbsolute)
  dirs.push(join(homedir(), '.local', 'bin'))
  if (!windows) dirs.push('/opt/homebrew/bin', '/usr/local/bin')
  return Array.from(new Set(dirs.map(dir => join(dir, filename))))
}

function options(file, signal) {
  const path = [...new Set([...candidates(), file].map(dirname))].join(delimiter)
  const env = { ...process.env, PATH: path, PYTHONUTF8: '1' }
  delete env.ELECTRON_RUN_AS_NODE
  return { cwd: homedir(), env, signal, windowsHide: true, timeout: 5000, maxBuffer: 1024 * 1024 }
}

async function preview(file, folder) {
  const reply = await run(file, ['desktop', 'init-preview', ...flags, '--repo-dir', folder],
    { ...options(file), timeout: 60000 })
  const { schema, binding, doctor_ok, needs_answers, diagnostics, wrote_files } = JSON.parse(reply.stdout)
  if (schema !== 'desktop.v1' || !text(binding) || typeof doctor_ok !== 'boolean' ||
      ![needs_answers, diagnostics, wrote_files].every(list => Array.isArray(list) && list.every(text)) ||
      wrote_files.length) throw Error('Invalid preview')
  return { binding, doctor_ok, needs_answers, diagnostics }
}

async function readStatus(selected, history = false, signal) {
  const paths = selected ? [selected] : candidates()
  let reason = '未找到本机 Loop'
  for (const file of paths) {
    try {
      await access(file, constants.X_OK)
      if (!(await stat(file)).isFile()) continue
    } catch {
      continue
    }
    const opts = options(file, signal)
    reason = '无法确认 Loop 版本，请选择可信的 Loop 可执行文件'
    try {
      const probe = await run(file, ['--version'], opts)
      const version = /^xxn-lite-loop (\d+\.\d+\.\d+[\w.+-]*)$/.exec(probe.stdout.trim())?.[1]
      if (!version) continue
      let catalog = null, supported = null, canPreview = false, canRead = false, canVerify = false, canRetro = false, canConfig = false, canTrial = false, canApply = false
      try {
        const { directory } = await import('../workbench/directory.js')
        const reply = await run(file, ['desktop', 'capabilities', ...flags], opts)
        const raw = JSON.parse(reply.stdout)
        catalog = directory(raw, version)
        const has = (verb, effect) => !!catalog && raw.protocol.some(v =>
          v.verb === verb && v.available === true && v.effect === effect)
        supported = ['observe', 'repos'].find(v => has(v, 'read'))
        canConfig = has('config-read', 'read')
        canTrial = canConfig && has('config-preview', 'preview')
        canApply = canTrial && has('config-apply', 'write')
        canRetro = supported && has('retro-reports', 'read')
        canRead = supported && has('issue-read', 'read')
        canVerify = canRead && has('verification-preview', 'preview')
        canPreview = has('init-preview', 'preview')
      } catch {
        if (signal?.aborted) return null
      }
      const args = supported ? ['desktop', supported, ...flags] : ['status', '--json']
      if (history) args.push('--include-ended')
      reason = '读取状态失败，请核对工程登记、平台登录和网络后重试'
      try {
        const { stdout } = await run(file, args, { ...opts, timeout: 60000, maxBuffer: 32 * 1024 * 1024 })
        reason = '返回资料未通过校验，请检查本机 Loop 版本后重试'
        const raw = JSON.parse(stdout)
        const status = supported ? raw.status : raw
        validate(status, history)
        if (supported === 'observe' && !raw.observation) throw Error('Missing observation')
        const data = toWorkbench(status, version, supported ? raw : null, history)
        return { state: 'ready', data: { ...data, directory: catalog, canVerify, canRetro, canPreview, canTrial, canApply }, previewFile: canPreview && file, configFile: canConfig && data.registry && file, issueFile: (canRead || canRetro) && file, canRead }
      } catch (error) {
        if (signal?.aborted) return null
        if (canConfig && error.stderr?.includes('models.partner'))
          reason = '个人偏好中的 models.partner 已废弃，请移除该项后重新检测'
        else if (canConfig && error.stderr?.includes('preferences.yaml'))
          reason = '偏好文件无法读取或校验失败，请用 loop config check --json 核对后重新检测'
        else if (error.stderr?.includes('slug_collision')) reason = '登记存在同名仓库冲突，请核对站点和工程标识'
        return { state: 'unavailable', reason, paths, previewFile: canPreview && file }
      }
    } catch {
      break
    }
  }
  return { state: 'unavailable', reason, paths }
}

function sameDocument(reply, expected) {
  const { design, request_text } = reply
  if (!expected) return design === null && (request_text === null || text(request_text))
  if (request_text !== null || design?.version !== expected.version) return false
  if (design.state !== 'matched') return ['missing', 'different'].includes(design.state) && design.text == null
  return text(design.text) && ['hash', 'design_hash', 'te_hash'].every(k => text(design[k]) && design[k] === expected[k])
}

async function readIssue(file, data, row, signal) {
  const args = ['desktop', 'issue-read', ...flags, '--identity', data.identity, '--issue', row.issue]
  if (row.design) args.push('--version', String(row.design.version))
  if (data.status.filter.include_ended) args.push('--include-ended')
  const { stdout } = await run(file, args, { ...options(file, signal), timeout: 60000, maxBuffer: 32 * 1024 * 1024 })
  const reply = JSON.parse(stdout)
  if (reply.schema !== 'desktop.v1' || reply.engine_version !== data.version || reply.identity !== data.identity)
    return { state: 'changed' }
  if (reply.state !== 'ready')
    return { state: ['denied', 'missing', 'changed'].includes(reply.state) ? reply.state : 'unavailable' }
  const { design, request_text, timeline } = reply
  const repo = data.repos.find(p => p.id === row.repo)
  if (reply.issue !== row.issue || reply.host !== repo.host || reply.forge !== repo.forge ||
      !sameDocument(reply, row.design) ||
      !Array.isArray(timeline) || !timeline.every(r => text(r.key) && typeof r.text === 'string' &&
        (r.checks == null || Array.isArray(r.checks))))
    return { state: 'changed' }
  return { state: 'ready', design, request_text, timeline, source: reply.source, host: repo.host }
}

function validScope(scope) {
  const list = data => Array.isArray(data) && data.every(text)
  const merge = m => [m.repo, m.unit, m.sha, m.receipt].every(text)
  const baselines = b => b && typeof b === 'object' && !Array.isArray(b) && Object.values(b).every(text)
  return scope && (scope.plan_version === null || Number.isSafeInteger(scope.plan_version)) &&
    (scope.brief === null || text(scope.brief)) && list(scope.notes) && list(scope.gaps) && list(scope.redo) && list(scope.pending) &&
    baselines(scope.baselines) && Array.isArray(scope.merges) && scope.merges.every(merge) &&
    ['required', 'minimum', 'maximum', 'missing', 'reusable', 'pending', 'change_checks'].every(k =>
      scope.counts[k] === null || Number.isSafeInteger(scope.counts[k]) && scope.counts[k] >= 0) &&
    Array.isArray(scope.items) && scope.items.every(r =>
      [r.id, r.title, r.reason, r.execution].every(text) && ['必验', '可复用', '未知'].includes(r.decision) &&
      [r.source, r.source_baseline, r.baseline].every(v => typeof v === 'string') && typeof r.missing === 'boolean' &&
      Array.isArray(r.merges) && r.merges.every(m => merge(m) && text(m.impact) && typeof m.affected === 'boolean')) &&
    Array.isArray(scope.change_checks) && scope.change_checks.every(c =>
      [c.id, c.impact, c.execution].every(text) && typeof c.baseline === 'string' && merge(c.change)) &&
    Array.isArray(scope.authorizations) && scope.authorizations.every(r =>
      [r.source, r.unit, r.scope, r.reason].every(text) && baselines(r.baselines))
}

async function verification(file, data, row, plan, signal) {
  const args = ['desktop', 'verification-preview', ...flags, '--identity', data.identity, '--issue', row.issue]
  if (data.status.filter.include_ended) args.push('--include-ended')
  if (plan !== null) args.push('--plan-stdin')
  const task = run(file, args, { ...options(file, signal), timeout: 60000, maxBuffer: 32 * 1024 * 1024 })
  if (plan !== null) {
    task.child.stdin.on('error', () => {})
    task.child.stdin.end(plan)
  }
  const result = JSON.parse((await task).stdout)
  const { state, design, current, estimate } = result
  if (result.schema !== 'desktop.v1' || result.engine_version !== data.version || result.identity !== data.identity)
    return { state: 'changed' }
  if (!['ready', 'unknown'].includes(state))
    return { state: ['changed', 'denied', 'missing'].includes(state) ? state : 'unavailable' }
  if (result.issue !== row.issue || current?.plan_version !== (row.plan?.version ?? null) ||
      ['version', 'design_hash', 'te_hash'].some(k => design[k] !== (row.design?.[k] ?? null)))
    return { state: 'changed' }
  if (!validScope(current) || !(result.latest_receipt === null || text(result.latest_receipt))) return null
  if (plan !== null && (!Array.isArray(estimate?.reasons) || !estimate.reasons.every(text) ||
      (estimate.state !== 'invalid' && (!['waiting', 'effective'].includes(estimate.state) || !validScope(estimate)))))
    return null
  return { state, design, current, estimate, latest_receipt: result.latest_receipt }
}

async function applyConfig(file, data, request) {
  const task = run(file, ['desktop', 'config-apply', ...flags],
    { ...options(file), timeout: 60000, maxBuffer: 32 * 1024 * 1024 })
  task.child.stdin.on('error', () => {})
  task.child.stdin.end(JSON.stringify(request))
  const { stdout, code = 0 } = await task.catch(error => error)
  if (code === 1) return { code, error: '配置已变化或无法无损保存。请核对文件，刷新后重新试算。' }
  if (code === 2) return { code, error: '工作会话禁止保存，请由搭档或独立桌面确认。' }
  const reply = JSON.parse(stdout)
  if (reply.schema !== 'desktop.v1' || reply.engine_version !== data.version ||
      ![0, 3, 4].includes(code)) throw Error('Unverified save')
  if (code === 3 && !reply.targets) return { code, error: '暂时无法写入，请核对后重试。' }
  if (!Array.isArray(reply.targets) || !Array.isArray(reply.actual) ||
      !request.edits.every(e => reply.targets.some(t => t.repo === (e.repo ?? null) && t.keys.includes(e.key))) ||
      (code === 0 && reply.targets.some(t => t.state !== 'verified'))) throw Error('Unverified result')
  return { code, targets: reply.targets, actual: reply.actual, warning: reply.warning }
}

module.exports = { verification, readRetro, applyConfig, readConfig, readIssue, readStatus, toWorkbench, filename, preview, previewConfig }

const { execFile } = require('node:child_process')
const { access, constants, stat } = require('node:fs/promises')
const { homedir } = require('node:os')
const { delimiter, dirname, isAbsolute, join } = require('node:path')
const { promisify } = require('node:util')
const { validate } = require('./contract.cjs')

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
    unique.set(issue, { ...i, repo: p.id, issue })
  }
  if (registry?.observation) validateObservation(registry.observation, unique)
  const canonical = list => list.map(id => byId.get(id.toLowerCase()).id)
  const inState = (...states) => repos.filter(p => states.includes(p.coverage)).map(p => p.id)
  return {
    observation: registry?.observation, personalPath: registry?.observation?.personal_path,
    version, identity: registry?.identity, capturedAt: new Date().toISOString(), groups, warnings: [], repos,
    uncoveredRepos: inState('missing_owner'),
    status: { ...status, issues: [...unique.values()],
      incomplete_repos: registry ? inState('incomplete', 'slug_collision', 'denied') : canonical(missing),
      offline_skipped_repos: registry ? inState('offline') : canonical(offline) },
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
      let catalog = null, supported = null, canPreview = false
      try {
        const { directory } = await import('../workbench/directory.js')
        const reply = await run(file, ['desktop', 'capabilities', ...flags], opts)
        const raw = JSON.parse(reply.stdout)
        catalog = directory(raw, version)
        const has = (verb, effect) => !!catalog && raw.protocol.some(v =>
          v.verb === verb && v.available === true && v.effect === effect)
        supported = ['observe', 'repos'].find(v => has(v, 'read'))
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
        return { state: 'ready', data: { ...data, directory: catalog, canPreview }, previewFile: canPreview && file }
      } catch (error) {
        if (signal?.aborted) return null
        if (error.stderr?.includes('slug_collision')) reason = '登记存在同名仓库冲突，请核对站点和工程标识'
        return { state: 'unavailable', reason, paths, previewFile: canPreview && file }
      }
    } catch {
      break
    }
  }
  return { state: 'unavailable', reason, paths }
}

module.exports = { readStatus, toWorkbench, filename, preview }

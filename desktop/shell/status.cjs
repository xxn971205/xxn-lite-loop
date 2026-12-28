const { execFile } = require('node:child_process')
const { access, constants, stat } = require('node:fs/promises')
const { homedir } = require('node:os')
const { delimiter, dirname, isAbsolute, join } = require('node:path')
const { promisify } = require('node:util')

const run = promisify(execFile)
const windows = process.platform === 'win32'
const filename = windows ? 'loop.exe' : 'loop'

function toWorkbench(status, version) {
  const { issues, incomplete_repos: missing, offline_skipped_repos: offline = [] } = status
  const text = value => typeof value === 'string' && value.length > 0
  if (status.schema_version !== 1 || !text(status.owner) || !status.summary ||
      status.filter?.include_ended !== false || !Array.isArray(issues) ||
      !issues.every(i => text(i.repo) && text(i.issue) && Number.isInteger(i.number) &&
        typeof i.title === 'string' && text(i.lifecycle)) ||
      ![missing, offline].every(list => Array.isArray(list) && list.every(text))) {
    throw new Error('Invalid status.v1')
  }
  const ids = new Set([...issues.map(i => i.repo), ...missing, ...offline])
  return {
    version, capturedAt: new Date().toISOString(), groups: {}, warnings: [],
    status: { ...status, offline_skipped_repos: offline },
    repos: Array.from(ids, id => ({
      id, groups: [], tracks: {},
      config: { ok: false, effective: {}, sources: {}, models: {}, files: {}, overrides: {} },
    })),
  }
}

function candidates() {
  const dirs = (process.env.PATH || '').split(delimiter).filter(isAbsolute)
  dirs.push(join(homedir(), '.local', 'bin'))
  if (!windows) dirs.push('/opt/homebrew/bin', '/usr/local/bin')
  return Array.from(new Set(dirs.map(dir => join(dir, filename))))
}

async function readStatus(selected) {
  const standard = candidates()
  const paths = selected ? [selected] : standard
  const path = [...new Set([...standard, ...paths].map(dirname))].join(delimiter)
  const env = { ...process.env, PATH: path, PYTHONUTF8: '1' }
  delete env.ELECTRON_RUN_AS_NODE
  const options = { cwd: homedir(), env, windowsHide: true, timeout: 5000, maxBuffer: 8192 }
  let reason = '未找到本机 Loop'
  for (const file of paths) {
    try {
      await access(file, constants.X_OK)
      if (!(await stat(file)).isFile()) continue
    } catch {
      continue
    }
    reason = '无法确认 Loop 版本，请选择可信的 Loop 可执行文件'
    try {
      const probe = await run(file, ['--version'], options)
      const version = /^xxn-lite-loop (\d+\.\d+\.\d+[\w.+-]*)$/.exec(probe.stdout.trim())?.[1]
      if (!version) continue
      reason = '读取状态失败，请核对工程登记、平台登录和网络后重试'
      const { stdout } = await run(file, ['status', '--json'], {
        ...options, timeout: 60000, maxBuffer: 32 * 1024 * 1024,
      })
      const data = toWorkbench(JSON.parse(stdout), version)
      try {
        const { directory } = await import('../workbench/directory.js')
        const reply = await run(file, ['desktop', 'capabilities', '--schema', 'desktop.v1', '--json'], {
          ...options, maxBuffer: 1024 * 1024,
        })
        data.directory = directory(JSON.parse(reply.stdout), version)
      } catch {
        data.directory = null
      }
      return { state: 'ready', data }
    } catch {
      break
    }
  }
  return { state: 'unavailable', reason, paths }
}

module.exports = { readStatus, toWorkbench, filename }

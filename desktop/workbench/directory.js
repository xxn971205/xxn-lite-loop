import { commands, configItems, retired, isReplacement } from './capabilities.js'
import { baseStages } from './scope.js'

export const consequences = {
  read: '只读查询', network: '联网检查，不写更新缓存', preview: '预览，可能更新传输缓存',
  write: '会写入', merge: '会合并分支并更新台账', recover: '会同步或补写记录',
  cooldown: '预筛会更新本机冷却状态', cursor: '保存游标会写入本机',
  file: '指定输出时会写文件', media: '会下载群内图片', notes: '应用变更会写便签或水位',
  send: '会发送群消息', install: '实际安装会修改本机目录', upgrade: '实际升级会替换本机版本',
}
const text = s => typeof s === 'string' && !!s.trim()
const same = (a, b) => Array.isArray(a) && a.length === b.length && b.every(v => a.includes(v))

function matchesField(f, row) {
  const scope = f.only === '登记' ? ['registration'] : f.only ? ['personal'] : ['personal', 'repo']
  const nullable = f.kind === 'model' || !!f.nullable
  if (!same(row.layers, scope) || row.nullable !== nullable || (nullable && !text(row.null)) ||
      row.empty_list !== (f.kind === 'texts') || !text(row.remove) || !Object.hasOwn(row, 'default') ||
      typeof row.lock !== 'string' || !!row.lock !== !!f.lock) return false
  if (Array.isArray(f.kind)) return row.type === 'enum' && same(row.values, f.lock ? ['开'] : f.kind) &&
    row.values.includes(row.default)
  if (f.kind !== row.type) return false
  if (f.kind === 'number') return row.min === f.min && row.max === f.max
  if (f.kind === 'model') return row.fallback === (baseStages.includes(f.key.slice(7)) ? 'stage' : null)
  return true
}

function matchesTool(c, row) {
  const example = c.cmd.endsWith(' --help') ? 'help' : c.kind === '预览' ? 'preview' : 'read'
  const effects = row.operation_effects
  const effect = effects?.[0]
  if (c.kind === '会发送' && effect !== 'send') return false
  if (c.kind === '会写入' && !['write', 'merge', 'recover'].includes(effect)) return false
  return row.cmd === c.cmd && row.example_effect === example && row.executable === false &&
    Array.isArray(effects) && effects.length === 1 && text(effects[0]) && Object.hasOwn(consequences, effects[0]) &&
    [row.authorization, row.directory, row.recovery, row.help].every(text)
}

export function directory(raw, version) {
  if (!/^4\./.test(version) || raw?.schema !== 'desktop.v1' || raw.engine_version !== version ||
      !Array.isArray(raw.protocol) || !raw.protocol.some(v =>
        v?.verb === 'capabilities' && v.available === true && v.effect === 'read')) return null
  const missing = []
  function match(rows, key, id, validate) {
    const found = Array.isArray(rows) ? rows.filter(row => row?.[key] === id) : []
    if (found.length === 1 && validate(found[0])) return found[0]
    missing.push(id)
  }
  const tools = {}, fields = {}, redirects = {}
  for (const c of commands) {
    const row = match(raw.tools, 'route', c.route, t => matchesTool(c, t))
    if (row) {
      const { cmd, example_effect, authorization, directory, recovery, help } = row
      tools[c.route] = { cmd, example_effect, authorization, directory, recovery, help, effect: row.operation_effects[0] }
    }
  }
  for (const f of configItems) {
    const row = match(raw.fields, 'key', f.key, t => matchesField(f, t))
    if (row) fields[f.key] = row
  }
  for (const old of retired) {
    const routes = commands.filter(c => isReplacement(c, old)).map(c => c.route).sort()
    const row = match(raw.retired, 'cmd', old.cmd, r => same(r.routes, routes) && text(r.reason))
    if (row) redirects[old.cmd] = { routes, reason: row.reason }
  }
  return { tools, fields, retired: redirects, missing }
}

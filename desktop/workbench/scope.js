import { confirmNames, gateNames, presets, valueAt, slots } from '../prototype/model.js'
import { modelList, sameValue } from '../prototype/preferences.js'

export const onlyMe = '@me'
export const draftKey = (repo, layer, k) => [layer, layer === '个人' ? '*' : repo.id, k].join('|')

export function personalContext(data) {
  const clean =
    data.personalConfig ||
    data.repos.find(
      (p) =>
        p.config.ok && p.config.files?.工程 === '未配置' && !Object.values(p.config.sources).includes('工程')
    )?.config
  return {
    id: onlyMe,
    isBase: true,
    groups: [],
    tracks: {},
    config: clean
      ? { ...clean, repoPath: null }
      : { ok: false, effective: {}, sources: {}, models: data.observation?.models || {}, files: {}, overrides: {} },
  }
}
export const singleRepo = (a) =>
  a.scope?.startsWith('r:') ? a.view.repos.find((p) => p.id === a.scope.slice(2)) : null
export function settingsContext(a, tab) {
  const one = singleRepo(a)
  if (tab === '角色模型') {
    const personal = personalContext(a.data)
    if (!a.data.personalConfig && a.data.observation) personal.config.ok = true
    return personal
  }
  return one || personalContext(a.data)
}
export function modelParts(id) {
  const match = /^(.+?)(\s*@(?:none|minimal|low|medium|high|xhigh|max|auto))$/i.exec(id || '')
  return match ? { name: match[1], effort: match[2].trim() } : { name: id || '', effort: '' }
}
export const roleKey = (f) => f.key.slice(7)
export const baseStages = ['intake', 'planning', 'delivery', 'verification', 'release']
export const namesFor = (entry) => entry?.candidates?.map((c) => c.model).join(' → ') || ''
export function roleSource(entry) {
  const s = entry?.source
  return s === '个人'
    ? '单独设置'
    : s === '沿用 stage'
    ? '沿用通用'
    : s === '当前会话'
    ? '当前会话默认'
    : s === '宿主默认'
    ? '工具默认'
    : '未核实'
}
export const effectiveModels = (model) => model?.candidates || []
export function stageOverrides(models, edits = {}) {
  return baseStages.filter((k) => {
    const e = edits[draftKey(null, '个人', 'models.' + k)]
    return e ? e.remove || e.value === null : models[k]?.source !== '个人'
  })
}
export function modelAfter(p, k, edits) {
  const pending = edits[draftKey(null, '个人', 'models.' + k)],
    info = p.config.models[k]
  if (pending && !pending.remove && pending.value !== null)
    return { source: '个人', candidates: modelList(pending.value), count: modelList(pending.value).length }
  if (!pending && info?.source === '个人') return info
  if (baseStages.includes(k)) {
    const def = modelAfter(p, 'stage', edits)
    if (def?.count) return { ...def, source: '沿用 stage' }
  }
  if (!pending && info?.source !== '沿用 stage') return info
  return { count: 0, candidates: [], source: k === 'subagent' ? '当前会话' : '宿主默认' }
}
export function builtIn(data, key) {
  const fromSource = valueAt(data.defaults, key)
  if (fromSource !== undefined) return fromSource
  const observed = data.repos.find((p) => p.config.ok && p.config.sources?.[key] === '内置')
  return valueAt(observed?.config.effective, key)
}
export function impactFor(data, edits, f, read, origin) {
  const key = f.key
  const base = personalContext(data)
  const me = edits[draftKey(base, '个人', key)]
  const direct = f.prop ? '登记' : '工程'
  return data.repos.map((repo) => {
    const local = edits[draftKey(repo, direct, key)]
    const before = read(repo, f),
      old = origin(repo, f)
    if (f.kind === 'model') {
      const next = modelAfter(base, roleKey(f), edits)
      return {
        repo,
        before,
        after: next,
        origin: next?.source,
        changed: namesFor(next) !== namesFor(before) || next?.source !== old,
        reason: '个人',
      }
    }
    const known = repo.config.ok && old !== '未核实'
    if (!known) return { repo, before, reason: 'unknown', origin: '未核实' }
    const fixed = local ? !local.remove : old === direct
    const prevBase = read(base, f)
    let after = before,
      src = old,
      reason = '保持'
    if (fixed) {
      if (local) {
        after = local.value
        src = direct
        reason = '指定'
      } else if (me) reason = '固定'
    } else if (!f.prop) {
      if (me) {
        if (me.remove) {
          after = builtIn(data, key)
          src = '内置'
        } else {
          after = me.value
          src = '个人'
        }
        reason = '沿用'
      } else if (local?.remove) {
        src = origin(base, f)
        after = prevBase
        reason = '恢复'
      }
    }
    return {
      repo,
      before,
      after,
      origin: src,
      was: old,
      reason,
      changed: !sameValue(after, before),
      sourceChanged: src !== old,
    }
  })
}
export const tierKeys = [
  ...confirmNames.map((n) => 'confirm.' + n),
  ...gateNames.map((n) => 'gates.' + n),
  'retro',
  'review_limit',
  'prod_verify',
]
// Explicit null review limits revert to the selected tier, including when
// the value is declared in a personal or per-project preference file.
export function resolveRoute(key, tier, value, source) {
  if (!tier || !Object.hasOwn(presets, tier) || !tierKeys.includes(key)) return { value, source }
  if (!source || source === '未核实') return { value: undefined, source: '未核实' }
  if (source !== '内置' && !(key === 'review_limit' && value === null)) return { value, source }
  return { value: key === 'prod_verify' ? false : presets[tier][tierKeys.indexOf(key)], source: tier }
}
export function routeValue(p, key, tier = '') {
  const cfg = p.config
  if (!cfg.ok) return { value: undefined, source: '未核实' }
  const source = cfg.sources[key] || '未核实'
  const value = valueAt(cfg.effective, key)
  if (tier && cfg.routes?.[tier] && tierKeys.includes(key))
    return { value: valueAt(cfg.routes[tier], key), source: source === '内置' || value === null ? tier : source }
  return resolveRoute(key, tier, value, source)
}
export function routeImpact(row, key, tier) {
  if (!tier || row.reason === 'unknown') return row
  const prev = resolveRoute(key, tier, row.before, row.was)
  const next = resolveRoute(key, tier, row.after, row.origin)
  return {
    ...row,
    before: prev.value,
    after: next.value,
    was: prev.source,
    origin: next.source,
    changed: !sameValue(prev.value, next.value),
    sourceChanged: prev.source !== next.source,
  }
}
export function personalUsage(data, f, source) {
  if (f.only === '个人') return '本机通用'
  let fixed = 0,
    unknown = 0
  for (const repo of data.repos) {
    const origin = repo.config?.ok ? source(repo, f) : null
    if (!origin || origin === '未核实') unknown++
    else if (origin === '工程') fixed++
  }
  return (
    [fixed && fixed + ' 仓另设', unknown && unknown + ' 仓待核实'].filter(Boolean).join(' · ') || '本机通用'
  )
}
export function flowStops(p, tier) {
  const set = (keys) => keys.filter((key) => ['开', '停'].includes(routeValue(p, key, tier).value))
  return { confirm: set(tierKeys.slice(0, 5)), gate: set(tierKeys.slice(5, 9)) }
}
export function variableRepos(repos, keys, source) {
  return repos.filter((p) => p.config.ok && keys.some((f) => source(p, f) === '工程'))
}
export function rolesUsing(models, k) {
  const names = new Set(effectiveModels(models[k]).map((c) => modelParts(c.model).name))
  return Object.keys(slots).filter(
    (other) => other !== k && effectiveModels(models[other]).some((c) => names.has(modelParts(c.model).name))
  )
}

export function impactSummary(rows) {
  const known = rows.filter((r) => r.reason !== 'unknown' && r.after !== undefined)
  const kept = known.filter((r) => !r.changed)
  return {
    changed: known.length - kept.length,
    kept: kept.length,
    unknown: rows.length - known.length,
    sourceOnly: kept.filter((r) => r.sourceChanged).length,
    fixed: kept.filter((r) => r.origin === '工程').length,
  }
}

// 日常偏好能够变化。历史路线仅对照状态记录实际包含的两个字段。
export function planEvidence(p, plan) {
  const tier = Object.hasOwn(presets, plan?.tier) ? plan.tier : null
  return ['review_limit', 'retro'].map((key) => {
    const num = key === 'review_limit'
    const has = (v) => (num ? Number.isInteger(v) && v > 0 : typeof v === 'boolean')
    const title = (v) => (has(v) ? (num ? v + ' 轮' : v ? '开启' : '关闭') : '未提供')
    const used = plan?.[key]
    const suggestion = p?.config?.ok && tier ? routeValue(p, key, tier) : {}
    return {
      key,
      label: num ? '本单审稿上限' : '本单复盘',
      used: title(used),
      now: title(suggestion.value),
      origin: suggestion.source,
      changed: has(used) && has(suggestion.value) && used !== suggestion.value,
      tier,
      comparable: has(suggestion.value) && has(used),
    }
  })
}

// Current preferences for the recorded role, never evidence of a past model call.
// See engine/actions.py _model_spec_for_role and paths.py DELIVERY_SUBSTAGE_RE.
export function configuredRole({ session, unit }) {
  if (session === '阶段') {
    if (typeof unit === 'string' && /^[1-5]$/.test(unit)) return baseStages[Number(unit) - 1]
    if (typeof unit === 'string' && /^3\.[1-9]\d*$/.test(unit)) return 'delivery'
    return 'stage'
  }
  return (
    new Map([
      ['裁决', 'ruling'],
      ['修复', 'fix'],
      ['复盘', 'retro'],
      ['跟进', 'follow'],
    ]).get(session) ?? null
  )
}

export function sessionChoice(data, session) {
  const role = configuredRole(session)
  if (!role) return null
  const setting = personalContext(data).config.models?.[role]
  const first = effectiveModels(setting)[0]
  const name = first ? first.model : setting?.count ? setting.count + ' 个候选' : roleSource(setting)
  const extra = first && setting.count > 1 ? setting.count - 1 : 0
  return { key: 'models.' + role, label: slots[role], name, extra, source: roleSource(setting) }
}

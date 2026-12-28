import { useEffect, useState } from './ui.jsx'
import { modelList, sameValue } from '../prototype/preferences.js'
import { routeValue } from './scope.js'

function operation(d) {
  const target = d.layer === '个人' ? { layer: 'personal' } : { layer: d.layer === '登记' ? 'registration' : 'repo', repo: d.id }
  if (d.remove) return { ...target, key: d.key, op: 'remove' }
  const value = d.kind === 'model' && d.value !== null ? modelList(d.value) : d.value
  return { ...target, key: d.key, op: 'set', value }
}

export function useTrial(data, edits, registration = '') {
  const [last, setLast] = useState()
  const { configId, canTrial } = data
  const operations = __REPLAY__ ? [] : Object.values(edits).filter(d => registration ? d.layer === '登记' && d.id === registration : d.layer !== '登记').map(operation)
  const request = operations.length ? JSON.stringify(operations) : ''
  useEffect(() => {
    if (!request || !configId || !canTrial) return
    let active = true
    const timer = setTimeout(async () => {
      const result = await window.loop.configPreview(configId, operations).catch(() => null)
      if (active) setLast({ configId, request, result: result || { error: '试算失败，请刷新后重试。' } })
    }, 180)
    return () => {
      active = false
      clearTimeout(timer)
    }
  }, [configId, canTrial, request])
  if (!request) return null
  if (!configId || !canTrial) return { error: '当前引擎不支持配置试算。' }
  return last?.configId === configId && last.request === request ? last.result : { pending: true }
}

export function trialRows(data, trial, key, tier = '') {
  return data.repos.map((repo, index) => {
    const config = trial.repos[index]
    if (!config.ok) return { repo, reason: 'unknown', origin: '未核实' }
    const impact = config.impact[key]
    if (!tier) return { repo, ...impact, sourceChanged: impact.source_changed }
    const before = routeValue(repo, key, tier)
    const after = routeValue({ config }, key, tier)
    return {
      repo, reason: impact.reason, before: before.value, after: after.value, was: before.source, origin: after.source,
      changed: !sameValue(before.value, after.value),
      sourceChanged: before.source !== after.source,
    }
  })
}

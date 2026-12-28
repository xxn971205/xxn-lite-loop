import { render } from '../vendor/preact.mjs'
import { h } from '../../workbench/ui.jsx'
import { Shell, pages } from '../../workbench/app.jsx'
import { commands, configItems } from '../../workbench/capabilities.js'
import { personalContext } from '../../workbench/scope.js'
import { examples } from '../../workbench/lookup.js'
import { bucket } from '../model.js'
import { demoState, scenes } from './demo.js'

const samples = Object.fromEntries(scenes.map(([id]) => [id, demoState(id)]))
const preview = location.hash.split('/')
const initialExample =
  preview[0] === '#lookup' ? examples.find(([key]) => key === preview[1])?.[1] : null
const initialScene =
  preview[0] === '#scene' && Object.hasOwn(samples, preview[1]) ? preview[1] : 'daily'
// Only allow known routes. Private page URLs never include a personal value or full path.
function openingIssue() {
  const tabs = new Map([
    ['design', 'design'],
    ['detail', 'summary'],
    ['activity', 'activity'],
    ['evidence', 'evidence'],
  ])
  if (preview[0] !== '#issues' || !tabs.has(preview[1])) return null
  const matches = samples[initialScene].status.issues.filter((item) => String(item.number) === preview[2])
  return matches.length === 1 ? { i: matches[0], tab: tabs.get(preview[1]) } : null
}
const initialIssue = openingIssue()
const initialTool = commands.find((c) => '#' + c.route === location.hash)
function landing() {
  const [k, f, field] = location.hash.slice(1).split('/')
  if (!Object.hasOwn(pages, k)) return ['home', {}]
  if (initialIssue) return [k, { filter: bucket(initialIssue.i) }]
  if (initialTool) return ['tools', { category: initialTool.category }]
  if (k === 'runtime')
    return [
      k,
      {
        tab:
          new Map([
            ['queue', '调度与排队'],
            ['patrol', '巡检与对账'],
            ['follow', '群跟进'],
          ]).get(f) || '会话',
        expand: field === 'groups',
      },
    ]
  if (k === 'settings') {
    if (f === 'team-hints')
      return [k, { tab: '提示词', hint: 'team', documentRepo: samples.daily.repos[0].id }]
    if (f === 'model-preview') return [k, { tab: '角色模型', highlight: 'models.delivery' }]
    if (f === 'review-preview') return [k, { tab: '总览' }]
  }
  const filter = ['all', 'planned', 'queue', 'paused', 'active', 'ended', 'backlog'].includes(f) ? f : 'all'
  const tabs = {
    rules: '确认与流程',
    limits: '并发与巡检',
    files: '文件与覆盖',
    hints: '提示词',
    roles: '角色模型',
    tracks: '工程与轨道',
    follow: '群跟进',
  }
  const hit =
    Object.hasOwn(tabs, f) &&
    configItems.find((item) => item.tab === tabs[f] && encodeURIComponent(item.key) === field)
  return [
    k,
    k === 'issues'
      ? {
          filter: f === 'total' ? 'total' : filter,
          mode: field === 'read' ? 'read' : field === 'board' ? 'board' : 'list',
        }
      : k === 'repos'
      ? { panel: ['setup', 'work', 'groups'].includes(f) ? f : 'setup' }
      : k === 'retro'
      ? {
          tab: {
            queue: '待盘点',
            friction: '摩擦记录',
            reports: '复盘报告',
            actions: '改进跟踪',
            results: '交付记录',
            method: '增量与脱敏',
          }[f],
        }
      : k === 'settings' && Object.hasOwn(tabs, f)
      ? { tab: tabs[f], highlight: hit?.key }
      : {},
  ]
}
const [entry, optionsAtStart] = landing()
function openingDialog() {
  if (initialExample) return { type: 'search', query: initialExample }
  if (initialTool) return { type: 'tool', c: initialTool }
  if (preview[0] !== '#settings') return null
  if (preview[1] === 'model-preview')
    return {
      type: 'edit',
      repo: personalContext(samples.daily),
      item: configItems.find((f) => f.key === 'models.delivery'),
      layer: '个人',
    }
  if (preview[1] === 'review-preview')
    return {
      type: 'edit',
      repo: samples.daily.repos[1],
      item: configItems.find((f) => f.key === 'review_limit'),
      layer: '工程',
    }
  return null
}

const replay = { samples, scenes, initialScene, entry, optionsAtStart, initialIssue, openingDialog }
render(<Shell replay={replay} />, document.getElementById('app'))

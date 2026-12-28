import { replacementFor } from './capabilities.js'
import { scopeOptions, uniqueRepo, includes, findIssue, titleFor, bucket, buckets, tag } from '../prototype/model.js'
import { intent, matchingSettings, lookupContext, findDocuments, questionFocus } from './lookup.js'

const routes = [
  ['home', '工作台', 'home'],
  ['issues', '需求池', 'stack'],
  ['inbox', '待我处理', 'inbox'],
  ['repos', '工程管理', 'folder'],
  ['settings', '配置中心', 'tune'],
  ['new', '新建需求', 'plus'],
  ['runtime', '运行与巡检', 'run'],
  ['retro', '复盘中心', 'chart'],
  ['tools', '工具与帮助', 'book'],
  ['appearance', '外观与快捷键', 'sun'],
  ['digest', '进度简报', 'note'],
]
const config = [
  ['角色模型', '角色模型', '候选顺序、分工与用途', 'cpu'],
  ['确认与流程', '确认与流程', '什么时候需要等我确认', 'branch'],
  ['并发与巡检', '并发与巡检', '上限、排队、检查与提醒', 'run'],
  ['文件与覆盖', '我的个人偏好', '个人设置与原文', 'file', { expandFile: '个人' }],
  ['提示词', '提示词 Hints', '个人、团队与本机分仓', 'book'],
  ['工程与轨道', '工程与轨道', '仓库、分支与平台策略', 'folder'],
  ['群跟进', '群跟进', '时间与提醒规则', 'chat'],
]
const supplemental = (kind, id) => (kind === 'model' ? 'cpu' : id ? 'folder' : 'tune')
export function discover({ data, scope, drafts, notes }, q, kind, items, describe, commands) {
  // Only an explicit, unique project in global search can override a filter.
  // A bare number or a body keyword stays in the current project.
  const text = q.normalize('NFKC').replace(/(\S)(#\d+)(?=\s|$)/g, '$1 $2')
  const named = kind === 'all' && /\S\s+\S/.test(text) ? lookupContext(data, '*', text) : null
  const specific = named?.scope.startsWith('r:')
  const ctx = specific ? { ...named, specific: true } : lookupContext(data, scope, q)
  const results = []
  const add = (group, row) => results.push({ group, scope: ctx.scope, ...row })
  const shortcut = (row) =>
    add(
      row.page === 'settings'
        ? 'settings'
        : row.page === 'issues' || row.page === 'inbox'
        ? 'issues'
        : 'actions',
      row
    )
  if (kind === 'settings' && !q) {
    for (const [tab, title, meta, icon, opt = {}] of config)
      shortcut({ title, meta, icon, page: 'settings', options: { tab, ...opt } })
  } else if (kind !== 'scope') {
    for (const item of intent({ ...ctx, notes })) shortcut(item)
  }
  if (kind !== 'settings' && kind !== 'scope') {
    const list = [...drafts.filter((i) => ctx.view.repos.some((r) => r.id === i.repo)), ...ctx.view.issues]
    const { terms, tab } = questionFocus(ctx.terms)
    const query = terms.join(' ')
    const matched = list.filter((i) => findIssue(i, query))
    if (/^\d+$/.test(query))
      matched.sort((a, b) => Number(String(b.number) === query) - Number(String(a.number) === query))
    for (const i of q ? matched : matched.slice(0, 3)) {
      const meta =
        tab === 'design'
          ? i.design?.text
            ? '需求设计'
            : '需求原文'
          : tab === 'deal'
          ? '待办'
          : bucket(i) === 'ended'
          ? tag(i)[0]
          : buckets[bucket(i)]
      add('issues', { i, tab, title: i.title, meta: titleFor(i) + ' · ' + meta, id: i.repo })
    }
  }
  if (q && kind !== 'scope') {
    for (const { item, repo } of matchingSettings(ctx, items, ctx.primary?.id)) {
      const chosen = repo && !repo.isBase
      const target = chosen ? 'r:' + repo.id : ctx.scope
      const use =
        item.kind === 'model'
          ? repo?.config?.models?.[item.key.slice(7)]?.candidates?.find((c) => c.use && includes(c.use, q))
              ?.use
          : null
      const label = chosen
        ? uniqueRepo(data, repo.id)
        : !repo
        ? '按工程查看'
        : use ||
          (item.kind === 'model' && item.group) ||
          (item.only === '个人' && '我的个人设置') ||
          '我的默认设置'
      add('settings', {
        title: item.label,
        meta: repo ? describe(repo, item) : item.tab,
        id: chosen ? repo.id : null,
        icon: supplemental(item.kind, chosen),
        repo: label,
        page: 'settings',
        scope: target,
        options: { tab: item.tab, repo: chosen ? repo.id : undefined, highlight: item.key },
      })
    }
  }
  if (kind !== 'scope' && kind !== 'settings') {
    for (const [page, title, icon] of routes) {
      if (includes(title, q) && !results.some((r) => r.page === page && r.title?.startsWith(title)))
        add('actions', { title, meta: '导航', page, icon })
    }
  }
  if (kind !== 'settings') {
    for (const [k, title] of scopeOptions(data)) {
      const id = k.startsWith('r:') ? k.slice(2) : null
      if (includes([title, id].join(' '), q))
        add('actions', {
          title,
          id,
          icon: 'folder',
          scope: k,
          switch: true,
          meta: k === scope ? '当前范围' : id ? '切换工程' : k.startsWith('g:') ? '切换工程组' : '清除范围',
        })
    }
  }
  if (q && kind !== 'settings' && kind !== 'scope') {
    const retired = replacementFor(q)
    if (retired) {
      const action = commands.find((c) => c.name === retired.name)
      if (action)
        add('actions', {
          title: retired.cmd + ' 已停用 · ' + retired.name,
          meta: retired.why,
          icon: 'terminal',
          page: 'tool',
          options: { c: { ...action, desc: retired.why + ' ' + action.desc } },
        })
    } else
      for (const c of commands)
        if (includes([c.name, c.cmd, c.desc].join(' '), q))
          add('actions', { title: c.name, meta: c.cmd, icon: 'terminal', page: 'tool', options: { c } })
  }
  if (q && kind !== 'scope')
    for (const doc of findDocuments(ctx, notes, kind))
      add('text', { ...doc, tab: doc.i ? 'design' : null, repo: doc.snippet })
  const scoped =
    kind === 'settings' ? results.filter((r) => r.group === 'settings' || r.group === 'text') : results
  return { results: scoped, context: ctx }
}

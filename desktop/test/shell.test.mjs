import { execFileSync } from 'node:child_process'
import { followView } from '../workbench/follow.js'
import { validate } from '../shell/contract.cjs'
import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import test from 'node:test'

const read = name => readFileSync('build/' + name, 'utf8')

test('only the isolated replay contains scenarios and platform preview', () => {
  const files = ['app.css', 'app.js', 'index.html', 'main.cjs', 'package.json', 'preload.cjs']
  assert.deepEqual(readdirSync('build/app').sort(), files)
  const app = files.map(file => read('app/' + file)).join('\n')
  assert.doesNotMatch(app, /#snapshot|ReadLocal|refresh\.py|切换场景|平台预览|示例数据|demoState|studio\/xxnBot-v2|多工程并行|unsafe-(inline|eval)/)
  assert.match(app, /选择可执行文件/)
  assert.ok(Buffer.byteLength(read('app/app.js') + read('app/app.css')) <= 800 * 1024)
  const replay = read('replay/app.js')
  for (const label of ['平台预览', '切换场景', '多工程并行']) assert.ok(replay.includes(label))
  assert.doesNotMatch(replay, /ipcRenderer|node:child_process/)
})

test('status v1 maps actual coverage without guessing missing repositories or exposing raw replies', async () => {
  const { toWorkbench } = await import('../shell/status.cjs')
  const status = {
    schema_version: 1, owner: 'alice', summary: {}, filter: { include_ended: false },
    issues: [{ repo: 'team/a', issue: 'team/a#1', number: 1, title: '<img src=x>', lifecycle: '在跑' }],
    incomplete_repos: ['team/b'], offline_skipped_repos: ['team/c'],
  }
  const data = toWorkbench(status, '4.1.2')
  assert.deepEqual(data.repos.map(r => r.id), ['team/a', 'team/b', 'team/c'])
  assert.equal(data.status.issues[0].title, '<img src=x>')
  assert.equal(data.repos[0].config.ok, false)
  for (const bad of [{ schema_version: 2 }, { issues: null }, { issues: [{}] }, { incomplete_repos: 'all' }]) {
    assert.throws(() => toWorkbench({ ...status, ...bad }, '4.1.2'))
  }
})

import { workspace } from '../shell/workspace.js'
import { demoState } from '../prototype/fixtures/demo.js'
import { scoped, portfolio, bucket } from '../prototype/model.js'
import { capacity } from '../workbench/capacity.js'
import { changesIn } from '../workbench/brief.js'

function sample(id = 'account', history = false) {
  const data = demoState('daily')
  delete data.changes
  data.identity = id
  data.status.filter.include_ended = history
  if (!history) data.status.issues = data.status.issues.filter(i => bucket(i) !== 'ended')
  for (const row of data.repos) {
    row.coverage = 'complete'
    row.registration = { allow_offline: false }
  }
  return { state: 'ready', data }
}

test('same-size replacements are visible only for twice-covered primary repos', async () => {
  const load = workspace()
  const a = sample(), b = sample()
  const [one, two, three] = a.data.repos.map(r => r.id)
  const inRepo = (data, repo) => data.status.issues.find(i => i.repo === repo)
  for (const repo of [one, two]) {
    inRepo(a.data, repo).history = { merged_prs: [{ pr: 1, head: 'old' }] }
    inRepo(b.data, repo).history = { merged_prs: [{ pr: 1, head: 'new' }] }
  }
  b.data.repos[0].registration.allow_offline = true
  b.data.repos[1].coverage = 'offline'
  b.data.status.offline_skipped_repos = [two]
  const gone = inRepo(b.data, three)
  b.data.status.issues = b.data.status.issues.filter(i => i.repo !== two && i !== gone)
  await load(async () => a)
  const { data } = await load(async () => b)
  const view = scoped(data, '*')
  const delta = changesIn({ data, view })
  assert.deepEqual(delta.issues.map(row => row.i.repo), [one])
  assert.ok(delta.issues[0].fields.includes('合并记录'))
  assert.deepEqual(delta.config, [{ repo: one, key: 'allow_offline' }])
  assert.deepEqual(delta.unseen, [[three, 1]])
  assert.equal(portfolio(view)[1].total, null)
  assert.equal(data.repos[1].lastSuccess.count, 4)
  assert.equal(changesIn({ data, view: scoped(data, 'r:' + two) }).size, 0)
})

test('history failure, mode and identity changes and stale responses never mix scans', async () => {
  const load = workspace()
  const a = sample()
  await load(async () => a)
  let finish
  const slow = load(() => new Promise(resolve => { finish = resolve }), true)
  const fresh = await load(async () => sample('new'))
  finish(sample('account', true))
  assert.equal(await slow, null)
  assert.equal(fresh.data.changes, undefined)
  const failed = await load(async () => ({ state: 'unavailable' }), true)
  assert.equal(failed.data.status.filter.include_ended, false)
  assert.equal(failed.data.status.issues.length, 16)
  assert.match(failed.message, /历史/)
  const history = await load(async () => sample('new', true), true)
  assert.equal(history.data.status.issues.length, 20)
  assert.equal(history.data.changes, undefined)
  const again = await load(async () => sample('new'))
  assert.equal(again.data.status.issues.length, 16)
  assert.equal(again.data.changes.issues.length, 0)
})

test('group membership reserves both quotas while the issue counts only in its primary repository', () => {
  const { data } = sample()
  const i = data.status.issues[0]
  const other = data.repos.find(p => p.id !== i.repo).id
  i.repos = [i.repo, other, other]
  i.active_sessions = [{ unit: '3.4', attempt: 1 }]
  data.status.issues = [i]
  data.groups = { primary: [i.repo], secondary: [other] }
  for (const p of data.repos) p.groups = Object.keys(data.groups).filter(g => data.groups[g].includes(p.id))
  assert.equal(scoped(data, 'g:primary').live.length, 1)
  assert.equal(scoped(data, 'g:secondary').live.length, 0)
  assert.deepEqual(capacity(data).rows.slice(0, 2).map(row => row.jobs.length), [1, 1])
})

test('invalid responses cannot replace the last verified summary or expose old text', async () => {
  const load = workspace()
  const first = sample()
  first.data.capturedAt = '2026-01-01T00:00:00Z'
  await load(async () => first)
  const broken = await load(async () => ({ state: 'unavailable', reason: '未通过校验' }))
  assert.deepEqual(broken.lastSuccess, { at: first.data.capturedAt, count: 16, history: false })
  assert.equal(broken.data, undefined)
  const other = await load(async () => sample('another'))
  assert.equal(other.lastSuccess, undefined)
  assert.equal(other.data.changes, undefined)
})

test('the CLI contract rejects invalid nested fields and wrong primary keys', async () => {
  const { toWorkbench } = await import('../shell/status.cjs')
  const { data } = sample()
  const status = { ...data.status, schema_version: 1, owner: 'a', summary: { total_issues: 16 } }
  assert.throws(() => validate(status, false))
  const i = { ...status.issues[0] }
  const raw = { ...status, issues: [i, { ...i, repo: i.repo.toUpperCase() }] }
  assert.equal(toWorkbench(raw, '4.1.2').status.issues.length, 1)
  assert.throws(() => toWorkbench({ ...raw, issues: [{ ...i, repo: 'different/repo' }] }, '4.1.2'))
})

let fixtures
function partialFixtures() {
  return fixtures ??= JSON.parse(execFileSync('uv', ['run', '--locked', '--offline', 'python', 'desktop/test/partial.py'],
    { cwd: '..', env: { ...process.env, PYTHONUTF8: '1' } }))
}

test('missing follow counts are distinct from zero and only those two keys may be omitted', () => {
  const status = structuredClone(partialFixtures()[0].reply.status)
  const issue = status.issues[0]
  const base = { group: 'A', active: true }
  for (const [counts, summaries, commitments] of [
    [{}, '未提供', '未提供'],
    [{ summaries_count: 0 }, 0, '未提供'],
    [{ commitments_count: 2 }, '未提供', 2],
  ]) {
    issue.history.follow = { ...base, ...counts }
    validate(status, false)
    const view = followView(issue, false)
    assert.deepEqual([view.summaries, view.commitments], [summaries, commitments])
  }
  for (const invalid of [{ active: true }, { group: 'A' }, { ...base, extra: 1 },
    { ...base, summaries_count: -1 }, { ...base, commitments_count: '0' }, { ...base, summaries_count: null }]) {
    issue.history.follow = invalid
    assert.throws(() => validate(status, false), /Invalid status/)
  }
})

test('partial PR reads keep both healthy and partially covered issues visible', async () => {
  const { toWorkbench } = await import('../shell/status.cjs')
  for (const [index, { reply, visible, partial }] of partialFixtures().entries()) {
    validate(reply.status, false)
    const data = toWorkbench(reply.status, reply.engine_version, reply)
    assert.equal(data.repos.find(p => p.id === partial).coverage, ['denied', 'incomplete'][index])
    for (const status of [reply.status, reply.status.summary, data.status]) {
      assert.deepEqual(status.incomplete_repos, [partial])
      assert.ok(!status.offline_skipped_repos?.length)
    }
    assert.deepEqual(data.status.issues.map(i => i.issue).sort(), visible.sort())
    const view = scoped(data, 'r:' + partial)
    assert.deepEqual(view.missing, [partial])
    assert.equal(portfolio(view)[0].total, 1)
  }
})

test('reply identity survives reordering but never another question, commit, conflict or repository', async () => {
  const { replyKey, activeReply, expireReplies } = await import('../workbench/issues.js')
  const question = { key: 'ask:合并主分支:mainline:p1:r1', topic: '合并主分支', summary: '是否合入',
    targets: { 'team/a': { base_branch: 'main', head: '12345678a' } } }
  const i = { issue: 'team/a#12', unanswered_asks: [question] }
  const key = replyKey(i, question)
  const drafts = { [key]: { issue: i.issue, note: '复核后再定' } }
  assert.equal(activeReply({ ...i, unanswered_asks: [{ key: 'another' }, question] }, key), true)
  for (const next of [{ ...i, issue: 'team/b#12' }, { ...i, unanswered_asks: [] },
    { ...i, unanswered_asks: [{ ...question, key: 'ask:new' }] },
    { ...i, unanswered_asks: [{ ...question, summary: '替换提问' }] },
    { ...i, unanswered_asks: [{ ...question, targets: { 'team/a': { base_branch: 'main', head: '12345678b' } } }] },
    { ...i, unanswered_asks: [question, { topic: '主干合并冲突' }] }]) {
    assert.equal(activeReply(next, key), false)
    const stale = expireReplies(drafts, [next])
    assert.equal(stale[key].expired, true)
    assert.equal(expireReplies(stale, [i])[key].expired, true)
  }
})

test('a cancelled body search cannot publish late text or cancel a concurrent reader', async () => {
  const { readingSession } = await import('../workbench/issues.js')
  const calls = [], canceled = [], results = []
  const reader = readingSession({
    issue: (id, ref) => new Promise(resolve => calls.push({ id, ref, resolve })),
    cancelIssue: (id, ref) => canceled.push([id, ref]),
  }, 7, (...args) => results.push(args))
  const ref = 'team/a#12'
  const search = reader.read(ref)
  const drawer = reader.read(ref)
  search.cancel()
  assert.deepEqual(canceled, [])
  drawer.cancel()
  assert.deepEqual(canceled, [[7, ref]])
  const newer = reader.read(ref)
  calls[0].resolve({ request_text: '过期' })
  calls[1].resolve({ request_text: '新正文' })
  await Promise.all([newer.done, search.done])
  assert.deepEqual(results, [[ref, { request_text: '新正文' }]])
})

test('originals are bound to the scanned registry, checkout and preference revisions', async () => {
  const { originals } = await import('../shell/config.cjs')
  const registry = { path: 'registry', revision: 'A' }
  const file = { path: 'prefs', revision: 'B', state: '有内容' }
  const config = { file: { path: 'project', revision: null, state: '未配置' } }
  const repo = { id: 'team/a', forge: 'github', host: 'github.com', config }
  const data = { version: '4.1.2', configScope: 'A', registry, personalConfig: { file }, repos: [repo] }
  const reply = {
    schema: 'desktop.v1', scope: data.configScope, engine_version: data.version, registry, personal: { file },
    hints: { layer: 'personal', text: 'private' },
    repos: [{ ...repo, hints: [{ layer: 'team' }, { layer: 'local' }] }],
  }
  assert.equal(originals(data, reply).library.hints.text, 'private')
  for (const patch of [
    { scope: 'B' },
    { registry: { ...registry, revision: 'C' } },
    { personal: { file: { ...file, path: 'other' } } },
    { personal: { file: { ...file, revision: 'D' } } },
    { repos: [{ ...reply.repos[0], host: 'other-site' }] },
    { repos: [{ ...reply.repos[0], config: { file: { ...config.file, revision: 'new' } } }] },
  ]) assert.equal(originals(data, { ...reply, ...patch }), null)
})

test('TE-27/28/29: search and review share candidates, scope and version-bound drafts', async () => {
  const { reviewSummary, reviewBreakdown, notesIn, allIdeas, draftFor } = await import('../workbench/retrospective.js')
  const { findDocuments } = await import('../workbench/lookup.js')
  const { data } = sample('alice', true)
  const summary = reviewSummary(data)
  assert.equal(reviewBreakdown(summary), '新增 1 · 补结 1 · 首次 1')
  const a = { data, view: scoped(data, '*'), scope: '*' }
  assert.equal(notesIn(a).unbound, 1)
  const global = notesIn(a).scoped.find(n => !n.refs?.length && !n.repo)
  const scope = 'r:' + data.repos[0].id
  const local = { data, scope, view: scoped(data, scope) }
  assert.ok(!notesIn(local).scoped.includes(global))
  assert.ok(!findDocuments({ ...local, terms: [global.text] }).some(r => r.options?.note === global.id))
  const ideas = allIdeas(a)
  assert.deepEqual(ideas.map(i => i.progress), ['已转单', '已验证', '已采纳', '待核实'])
  const original = draftFor('idea', ideas[3], data.repos)
  assert.equal(original.repo, '')
  ideas[3].report.plan_sha256 = 'f'.repeat(64)
  assert.notEqual(draftFor('idea', allIdeas(a)[3], data.repos).from, original.from)
})

test('MetricRows renders legacy values and separates active time from the scheduling window', async () => {
  const { build } = await import('esbuild')
  const { outputFiles } = await build({
    entryPoints: ['workbench/ops.jsx'], bundle: true, write: false, format: 'esm',
    jsxFactory: 'h', jsxFragment: 'Fragment', define: { __REPLAY__: 'false' },
  })
  const { MetricRows } = await import('data:text/javascript;base64,' + Buffer.from(outputFiles[0].contents).toString('base64'))
  function text(node) {
    if (Array.isArray(node)) return node.map(text).join('')
    if (node == null || typeof node === 'boolean') return ''
    if (typeof node !== 'object') return String(node)
    return text(typeof node.type === 'function' ? node.type(node.props) : node.props.children)
  }
  const rows = control => text(MetricRows({ i: {
    cost_breakdown: { total: { cost_usd: 0 } }, duration_breakdown: { 控制面调度: control },
  } }))
  assert.match(rows({ seconds: 0 }), /总成本\$0\.00.*控制面调度静默空窗 未提供0 秒/)
  assert.match(rows({ seconds: 4800, active_seconds: '未提供', window_seconds: 4800 }),
    /控制面调度窗口 1 小时 20 分 · 静默空窗 未提供未提供/)
  assert.match(rows({ seconds: '未提供', window_seconds: 4800, silent_idle_seconds: '未提供' }),
    /控制面调度窗口 1 小时 20 分 · 静默空窗 未提供未提供/)
  assert.match(rows({ seconds: 300, window_seconds: 4800, silent_idle_seconds: 4500 }),
    /控制面调度窗口 1 小时 20 分 · 静默空窗 1 小时 15 分5 分钟/)
})

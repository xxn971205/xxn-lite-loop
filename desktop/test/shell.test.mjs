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
  const { validate } = await import('../shell/contract.cjs')
  const { toWorkbench } = await import('../shell/status.cjs')
  const { data } = sample()
  const status = { ...data.status, schema_version: 1, owner: 'a', summary: { total_issues: 16 } }
  assert.throws(() => validate(status, false))
  const i = { ...status.issues[0] }
  const raw = { ...status, issues: [i, { ...i, repo: i.repo.toUpperCase() }] }
  assert.equal(toWorkbench(raw, '4.1.2').status.issues.length, 1)
  assert.throws(() => toWorkbench({ ...raw, issues: [{ ...i, repo: 'different/repo' }] }, '4.1.2'))
})

test('partial PR reads keep both healthy and partially covered issues visible', async () => {
  const { execFileSync } = await import('node:child_process')
  const { validate } = await import('../shell/contract.cjs')
  const { toWorkbench } = await import('../shell/status.cjs')
  const fixtures = JSON.parse(execFileSync('uv', ['run', '--locked', '--offline', 'python', 'desktop/test/partial.py'],
    { cwd: '..', env: { ...process.env, PYTHONUTF8: '1' } }))
  for (const [index, { reply, visible, partial }] of fixtures.entries()) {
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

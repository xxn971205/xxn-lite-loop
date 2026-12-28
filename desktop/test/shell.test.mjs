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

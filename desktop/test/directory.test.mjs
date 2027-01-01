import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import test from 'node:test'
import { commands, configItems, retired, isReplacement } from '../workbench/capabilities.js'
import { directory } from '../workbench/directory.js'

const raw = JSON.parse(execFileSync('uv', [
  'run', '--locked', '--offline', 'python', '-m', 'xxn_lite_loop',
  'desktop', 'capabilities', '--schema', 'desktop.v1', '--json',
], { cwd: '..', env: { ...process.env, PYTHONUTF8: '1' } }))
const version = raw.engine_version
const check = value => directory(value, version)

test('every desktop.v1 entry matches the workbench by identity, effect and scope', () => {
  const result = check(raw)
  assert.deepEqual(result.missing, [])
  assert.equal(raw.fields.length, 46)
  assert.equal(raw.tools.length, 84)
  assert.equal(raw.retired.length, 2)
  assert.equal(raw.protocol.length, 12)
  for (const { key } of configItems) assert.ok(result.fields[key], key)
  for (const c of commands) {
    const t = result.tools[c.route]
    assert.equal(t.cmd, c.cmd)
    if (c.kind.startsWith('会')) {
      assert.equal(t.example_effect, 'help')
      assert.match(t.cmd, / --help$/)
      assert.ok(['write', 'merge', 'recover', 'send'].includes(t.effect), c.cmd)
    }
  }
  for (const old of retired) {
    assert.deepEqual(result.retired[old.cmd].routes, commands.filter(c => isReplacement(c, old)).map(c => c.route).sort())
  }
  assert.equal(result.tools['tools/follow-send'].effect, 'send')
  assert.equal(result.tools['tools/patrol'].effect, 'cooldown')
  assert.match(result.tools['tools/new'].authorization, /搭档/)
  assert.equal(result.tools['tools/merge'].effect, 'merge')
  assert.match(result.tools['tools/sync'].recovery, /对账/)
})

test('missing protocol or unknown version retains local reference only', () => {
  for (const value of [undefined, null, {}, { ...raw, schema: 'desktop.v2' }, { ...raw, protocol: [] },
    { ...raw, engine_version: '99.1.0' }]) assert.equal(check(value), null)
  assert.equal(directory({ ...raw, engine_version: '99.1.0' }, '99.1.0'), null)
})

test('one missing or changed entry degrades locally, including same-size replacements', () => {
  for (const [key, mutate] of [
    ['tools/new', d => { d.tools.find(t => t.route === 'tools/new').executable = true }],
    ['tools/new', d => { d.tools.find(t => t.route === 'tools/new').operation_effects = ['read'] }],
    ['tools/new', d => { d.tools.find(t => t.route === 'tools/new').cmd = 'loop new' }],
    ['tools/new', d => { d.tools.find(t => t.route === 'tools/new').operation_effects = ['unknown'] }],
    ['tools/new', d => { d.tools.find(t => t.route === 'tools/new').route = 'tools/other' }],
    ['models.delivery', d => { d.fields.find(f => f.key === 'models.delivery').fallback = null }],
    ['models.delivery', d => { d.fields.find(f => f.key === 'models.delivery').layers.push('repo') }],
    ['models.delivery', d => { d.fields.find(f => f.key === 'models.delivery').key = 'models.unknown' }],
    ['confirm.承接', d => { d.fields.find(f => f.key === 'confirm.承接').values = ['开', '未知'] }],
    ['loop ask', d => { d.retired.shift() }],
  ]) {
    const candidate = structuredClone(raw)
    mutate(candidate)
    const result = check(candidate)
    assert.deepEqual(result.missing, [key])
    assert.equal(result.tools['tools/status-json'].cmd, 'loop status --json')
    assert.equal(result.tools[key] || result.fields[key] || result.retired[key], undefined)
  }
})

function checkInventory(data) {
  for (const [rows, mapped, key] of [
    [data.tools, commands, 'route'], [data.fields, configItems, 'key'], [data.retired, retired, 'cmd'],
  ]) {
    assert.deepEqual(rows.map(r => r[key]).sort(), mapped.map(r => r[key]).sort())
  }
  assert.deepEqual(check(data).missing, [])
}

test('TE-35 unclassified engine entries and deleted routes fail independently', () => {
  checkInventory(raw)
  for (const [name, change] of [
    ['tools/extra', data => data.tools.push({ route: 'tools/extra' })],
    ['tools/new', data => { data.tools = data.tools.filter(t => t.route !== 'tools/new') }],
    ['new_field', data => data.fields.push({ key: 'new_field' })],
    ['models.extra', data => data.fields.push({ key: 'models.extra' })],
    ['models.delivery', data => data.fields.find(f => f.key === 'models.delivery').layers.push('repo')],
    ['tools/new', data => { data.tools.find(t => t.route === 'tools/new').executable = true }],
  ]) {
    const copy = structuredClone(raw)
    change(copy)
    assert.throws(() => checkInventory(copy), e => e instanceof assert.AssertionError && e.message.includes(name), name)
    checkInventory(raw)
  }
})

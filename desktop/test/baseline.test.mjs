import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import test from 'node:test'
import { demoState, scenes } from '../prototype/fixtures/demo.js'
import { attention, bucket } from '../prototype/fixtures/model.js'
import { tasks } from '../prototype/fixtures/scenarios.js'
import { verifySources, verifyTokens } from '../verify.mjs'

const read = path => readFileSync(path, 'utf8')

test('five isolated scenarios match the prototype counts', () => {
  const expected = {
    daily:   [7, 5, 3, 1, 4, 3],
    single:  [1, 0, 0, 0, 3, 0],
    partial: [2, 2, 1, 0, 1, 1],
    planned: [0, 5, 3, 0, 4, 0],
    idle:    [0, 0, 0, 0, 4, 0],
  }
  assert.deepEqual(scenes.map(([id]) => id), Object.keys(expected))
  for (const [id] of scenes) {
    const { repos, status: { issues } } = demoState(id)
    const counts = ['active', 'planned', 'queue', 'paused', 'ended'].map(
      key => issues.filter(issue => bucket(issue) === key).length
    )
    assert.deepEqual([...counts, issues.filter(attention).length], expected[id], id)
    assert.equal(issues.length, counts.reduce((sum, n) => sum + n))
    if (id === 'daily') {
      const open = issues.filter(issue => bucket(issue) !== 'ended')
      assert.deepEqual(repos.map(r => open.filter(i => i.repo === r.id).length), [5, 4, 3, 4])
    }
    issues.length = 0
    assert.ok(demoState(id).status.issues.length)
  }
})

test('all 43 walks retain their route, action and expected result', () => {
  const groups = { W: 7, D: 7, C: 10, R: 6, L: 7, P: 6 }
  const ids = Object.entries(groups).flatMap(([group, n]) =>
    Array.from({ length: n }, (_, i) => group + String(i + 1).padStart(2, '0')))
  assert.deepEqual(tasks.map(t => t.id), ids)
  for (const task of tasks) assert.ok(task.to && task.action && task.outcome, task.id)
})

test('replacing a color, font size or source fails before distribution', () => {
  const original = JSON.parse(read('prototype/tokens.json'))
  verifyTokens(original)
  for (const [change, key] of [
    [t => { t.colors.dark.bg = '#000' }, /colors.dark.bg/],
    [t => { t.typography[0].size++ }, /typography.0.size/],
  ]) {
    const changed = structuredClone(original)
    change(changed)
    assert.throws(() => verifyTokens(changed), key)
  }
  assert.throws(() => verifySources(path => path.endsWith('scenarios.js') ? '' : read(path)), /scenarios.js/)
  verifySources(read)
})

test('only reusable styles, tokens and licensed runtime ship in the foundation', () => {
  assert.deepEqual(readdirSync('dist').sort(), ['runtime.css', 'runtime.js', 'tokens.json'])
  assert.equal(read('dist/tokens.json'), read('prototype/tokens.json'))
  assert.match(read('dist/runtime.css'), /--ink:/)
  assert.ok(read('dist/runtime.js').includes(read('prototype/vendor/PREACT-LICENSE.txt').trim()))
  for (const file of readdirSync('dist')) {
    assert.doesNotMatch(read('dist/' + file), /ReadLocal|#snapshot|demoState|studio\/xxnBot-v2|多工程并行/)
  }
})

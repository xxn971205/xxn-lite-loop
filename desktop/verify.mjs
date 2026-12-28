import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { designTokens } from './prototype/design.mjs'

const read = path => readFileSync(path, 'utf8')
const sources = JSON.parse(read('prototype/sources.json'))

export function verifySources(load = read) {
  for (const [file, expected] of Object.entries(sources.files)) {
    const digest = createHash('sha256').update(load('prototype/' + file)).digest('hex')
    if (digest !== expected) throw new Error('Prototype SHA-256 mismatch: ' + file)
  }
}

function compare(actual, expected, path) {
  if (actual === expected) return
  if (actual && expected && typeof actual === 'object' && typeof expected === 'object'
      && Array.isArray(actual) === Array.isArray(expected)) {
    for (const key of new Set([...Object.keys(actual), ...Object.keys(expected)])) {
      compare(actual[key], expected[key], path + '.' + key)
    }
    return
  }
  throw new Error(path + ': expected ' + expected + ', got ' + actual)
}

export function verifyTokens(baseline = JSON.parse(read('prototype/tokens.json'))) {
  const generated = designTokens(file => read('prototype/' + file))
  compare(baseline, generated, 'tokens.json')
  return generated
}

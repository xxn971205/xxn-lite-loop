import { readFileSync, rmSync, mkdirSync, writeFileSync } from 'node:fs'
import { build } from 'esbuild'
import { verifySources, verifyTokens } from './verify.mjs'

const tokens = verifyTokens()
verifySources()
rmSync('dist', { recursive: true, force: true })
mkdirSync('dist')
writeFileSync('dist/tokens.json', JSON.stringify(tokens, null, 2) + '\n')
const license = readFileSync('prototype/vendor/PREACT-LICENSE.txt', 'utf8')
await build({
  entryPoints: ['runtime.js'],
  bundle: true,
  format: 'esm',
  outdir: 'dist',
  banner: { js: '/*! Preact 11.2.0\n' + license + ' */' },
})

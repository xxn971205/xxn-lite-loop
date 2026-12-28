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

for (const name of ['app', 'replay', 'spec']) {
  const outdir = 'build/' + name
  const spec = name === 'spec'
  const entry = name === 'app' ? 'shell/connect.jsx' : 'prototype/fixtures/' + name + '.jsx'
  const styles = ['base', 'workspace', 'panels', ...(spec ? ['fixtures/spec'] :
    ['portfolio', 'app', 'reader', 'configure', 'review', 'overview'])]
  rmSync(outdir, { recursive: true, force: true })
  mkdirSync(outdir, { recursive: true })
  const html = readFileSync('shell/index.html', 'utf8')
  writeFileSync(outdir + '/index.html', spec ? html.replace('data-view="app"', 'data-view="spec"') : html)
  const css = styles.map(file => readFileSync('prototype/' + file + '.css', 'utf8'))
  if (name === 'app') css.push(readFileSync('shell/connect.css', 'utf8'))
  writeFileSync(outdir + '/app.css', css.join('\n'))
  const result = await build({
    entryPoints: [entry], outfile: outdir + '/app.js', bundle: true, metafile: true,
    format: 'iife', charset: 'utf8', jsxFactory: 'h', jsxFragment: 'Fragment',
    define: { __REPLAY__: String(name !== 'app') }, minify: true,
    banner: { js: '/*! Preact 11.2.0\n' + license + ' */' },
  })
  if (name === 'app' && Object.keys(result.metafile.inputs).some(file => file.includes('fixtures/'))) {
    throw new Error('Fixture imported by production renderer')
  }
}
await build({
  entryPoints: ['shell/main.cjs', 'shell/preload.cjs'], bundle: true, platform: 'node',
  outdir: 'build/app', outExtension: { '.js': '.cjs' }, external: ['electron'],
})
const { name, version } = JSON.parse(readFileSync('package.json'))
writeFileSync('build/app/package.json', JSON.stringify({ name, version, productName: 'Lite Loop', main: 'main.cjs' }))

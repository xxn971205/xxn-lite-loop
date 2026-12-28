const { viewport, fail } = require('./harness.cjs')
const { app, BrowserWindow } = require('electron')
const assert = require('node:assert/strict')
const { resolve } = require('node:path')
const { setTimeout: delay } = require('node:timers/promises')

app.setPath('userData', resolve('build/workspace-profile'))
app.whenReady().then(async () => {
  const win = new BrowserWindow({ show: false,
    webPreferences: { partition: 'workspace', backgroundThrottling: false } })
  const js = code => win.webContents.executeJavaScript(code)
  async function visit(hash) {
    await win.loadURL('about:blank')
    await win.loadFile(resolve('build/replay/index.html'), { hash })
    await viewport(win.webContents, 1440, 920)
    await delay(80)
  }
  const click = async (selector, label = '', index = 0) => {
    await js(`[...document.querySelectorAll('${selector}')].filter(b => b.textContent.includes('${label}'))[${index}].click()`)
    await delay(45)
  }
  async function checkPool(length) {
    const titles = selector => js(`Array.from(document.querySelectorAll('${selector}'), b => b.textContent).sort()`)
    const list = await titles('.issue-line .issue-title')
    assert.equal(list.length, length)
    await click('.modes button', '看板')
    assert.deepEqual(await titles('.kanban-card b'), list)
    await click('.modes button', '连读')
    assert.deepEqual(await titles('.shelf-list button b'), list)
  }
  for (const [selector, label, count] of [
    ['.donut-label', '', 16], ['.legend button', '推进中', 7], ['.legend button', '已规划', 5],
    ['.legend button', '待规划', 3], ['.legend button', '已暂停', 1], ['.history-jump', '', 4],
    ['.distribution-switch h2 button', '', 20],
  ]) {
    await visit('home')
    await click(selector, label)
    await checkPool(count)
  }
  await visit('home')
  await click('.attention .quiet')
  assert.equal(await js("document.querySelectorAll('.need-list button').length"), 3)
  for (const [idx, count] of [5, 4, 3, 4].entries()) {
    await visit('repos/work')
    await click('.mix-sum', '', idx)
    await checkPool(count)
  }
  for (const [label, count] of [['未开工', 8], ['未结束', 16]]) {
    await visit('lookup/backlog')
    await click('.search-results button', label)
    await checkPool(count)
  }
  console.log('W01 W02 D01: donut, totals, inbox, primary repositories, backlog and three pool views OK')
  for (const [scene, expected] of [['single', '当前需求'], ['planned', '未开工 8'], ['idle', '暂无在办需求'],
    ['partial', '未配置账号']]) {
    await visit('scene/' + scene)
    assert.ok(await js(`document.body.innerText.includes('${expected}')`), scene)
  }
  await visit('repos/setup')
  await click('.access-line')
  assert.ok(await js("document.body.innerText.includes('本地主检出')"))
  console.log('W03 W04 W05: single, planned, idle, partial and registry OK')
  await visit('home')
  await click('.change-open')
  for (const index of [0, -1]) {
    const before = await js(`(() => {
      const body = document.querySelector('dialog.digest .dialog-body')
      const item = [...body.querySelectorAll('.fieldline')].at(${index})
      item.scrollIntoView()
      const position = [item.textContent, body.scrollTop]
      item.click()
      return position
    })()`)
    await delay(60)
    await click(index ? '.context-back' : '.drawer [aria-label=关闭]')
    assert.deepEqual(await js("[document.activeElement.textContent, document.querySelector('dialog.digest .dialog-body').scrollTop]"), before)
  }
  console.log('W06: returned from both issue and configuration to the same row and scroll position')
  app.exit()
}).catch(fail)

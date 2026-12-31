import { render } from '../prototype/vendor/preact.mjs'
import { h, Button, Logo, useState, useEffect, useRef } from '../workbench/ui.jsx'
import { Shell } from '../workbench/app.jsx'
import { workspace } from './workspace.js'
import { Preview } from '../workbench/preview.jsx'

function Connect() {
  const [result, show] = useState()
  const [busy, setBusy] = useState(true)
  const [scan] = useState(workspace)
  const pending = useRef()
  async function load(method, dirty = false) {
    if (pending.current === method) return
    pending.current = method
    setBusy(true)
    const previous = result?.data
    let scanId
    const request = async () => {
      const reply = await method()
      scanId = reply?.scanId
      return reply
    }
    const next = await scan(request, method === window.loop.history, reply => {
      if (!dirty) return true
      if (previous.identity && reply.data && !reply.data.identity && reply.data.status.owner === previous.status.owner) {
        show({ state: 'ready', data: { ...previous, directory: null, canPreview: false, canTrial: false, canApply: false },
          message: '未能核对本机能力，保留上次快照和草稿。' })
        return false
      }
      if (reply.data && reply.data.status.owner === previous.status.owner &&
          reply.data.identity === previous.identity) return true
      const discard = confirm('连接中断或工程身份已改变。继续会丢弃本窗口草稿和便签，取消则保留原窗口。')
      if (!discard) show({ ...result, message: '刷新未完成，保留上次快照和草稿。' })
      return discard
    })
    const accepted = !!scanId && next?.scanId === scanId
    if (scanId) window.loop.finishScan(scanId, accepted)
    if (next) show(next)
    if (pending.current === method) {
      pending.current = null
      setBusy(false)
    }
    return accepted
  }
  useEffect(() => { load(window.loop.status) }, [])
  if (result?.state === 'ready') {
    return <Shell key={result.data.identity || result.data.status.owner} liveData={result.data}
      busy={busy} message={result.message}
      refresh={(dirty, history) => load(history ? window.loop.history : window.loop.status, dirty)} />
  }
  return (
    <main class="connect">
      <section class="box stack">
        <Logo size={32} />
        <h1 role="status">{busy ? '正在检测本机 Loop…' : result?.reason}</h1>
        {!busy && (
          <div class="stack">
            <p>仅连接已安装的 Loop。未连接时不会载入示例或安装软件。</p>
            {result.lastSuccess && <p>上次查全于 {new Date(result.lastSuccess.at).toLocaleString('zh-CN')}，
              当时{result.lastSuccess.history ? '含历史' : '未结束'} {result.lastSuccess.count} 条。本次状态未知。</p>}
            {result.canPreview && <Preview />}
            {!!result.paths.length && <details>
              <summary>已检查的路径</summary>
              {result.paths.map(path => <div key={path}><code>{path}</code></div>)}
            </details>}
            <div class="line wrap g8">
              <Button cl="primary" onClick={() => load(window.loop.select)}>选择可执行文件…</Button>
              <Button cl="outline" onClick={() => load(window.loop.status)}>重新检测</Button>
            </div>
          </div>
        )}
      </section>
    </main>
  )
}
render(<Connect />, document.getElementById('app'))

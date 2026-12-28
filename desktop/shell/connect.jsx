import { render } from '../prototype/vendor/preact.mjs'
import { h, Button, Logo, useState, useEffect } from '../workbench/ui.jsx'
import { Shell } from '../workbench/app.jsx'

function Connect() {
  const [result, show] = useState()
  const [busy, setBusy] = useState(true)
  async function load(method, dirty = false) {
    setBusy(true)
    try {
      const next = await method()
      if (!next) return
      if (dirty && (next.state !== 'ready' || next.data.status.owner !== result.data.status.owner)) {
        if (!confirm('连接中断或负责人已改变。继续会丢弃本窗口草稿和便签，取消则保留原窗口。')) return
      }
      show(next)
    } catch {
      if (dirty) return alert('连接中断，已保留原窗口和草稿。')
      show({ state: 'unavailable', reason: '本机连接中断', paths: [] })
    } finally {
      setBusy(false)
    }
  }
  useEffect(() => { load(window.loop.status) }, [])
  if (result?.state === 'ready') {
    return <Shell key={result.data.status.owner} liveData={result.data}
      refresh={dirty => !busy && load(window.loop.status, dirty)} />
  }
  return (
    <main class="connect">
      <section class="box stack">
        <Logo size={32} />
        <h1 role="status">{busy ? '正在检测本机 Loop…' : result?.reason}</h1>
        {!busy && (
          <div class="stack">
            <p>仅连接已安装的 Loop。未连接时不会载入示例或安装软件。</p>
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

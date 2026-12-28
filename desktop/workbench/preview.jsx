import { h, Button, Note, useState } from './ui.jsx'

const labels = {
  registered: '已登记且已绑定', unregistered: '未登记', unbound: '已登记，未绑定此目录',
  unknown: '无法确认工程', mode: '单仓或多仓', owner: '站点账号', allow_no_ci: '缺少流水线时的策略',
  allow_mainline_merge: '合并主分支策略', verify_cmd: '验证命令', origin: '无法识别远端仓库',
  config: '工程登记', preferences: '偏好文件', loop_home: '本机目录', loop_home_layout: '目录结构',
}
const label = key => labels[key] || key

export function Preview() {
  const [busy, setBusy] = useState(false)
  const [result, set] = useState(null)
  async function choose() {
    if (busy) return
    setBusy(true)
    try {
      set(await window.loop.preview())
    } catch {
      set({ error: '预览中断，请重新选择工程。' })
    } finally {
      setBusy(false)
    }
  }
  return <div class="stack g12">
    <Button cl="outline" onClick={choose} disabled={busy}>{busy ? '正在预览…' : '选择主检出并预览…'}</Button>
    {result?.error ? <Note tone="red">{result.error}</Note> : result && <section role="status" class="stack g8">
      <b>{label(result.binding)} · {result.doctor_ok ? '本机体检通过' : '本机体检未通过'}</b>
      {!!result.needs_answers.length && <div>待补充　{result.needs_answers.map(label).join('、')}</div>}
      {!!result.diagnostics.length && <div>请核对　{result.diagnostics.map(label).join('、')}</div>}
      <small>未写入登记或提示文件。请在所选主检出运行 loop init 核对并完成接入。</small>
    </section>}
  </div>
}

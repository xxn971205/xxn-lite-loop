import { h, Button, Dialog, DialogTitle, Note, Pill, useEffect, useRef, useState } from './ui.jsx'

const states = { verified: '已核实', unchanged: '文件未改', changed: '已被修改', unknown: '待核实' }
const headings = ['偏好已保存', '保存被拒绝', '没有保存权限', '写入未完成', '部分写入或回读未完成']

function value(v, key) {
  if (key === 'default_track' && v === null) return '未设置'
  if (typeof v === 'boolean') return v ? '开启' : '关闭'
  return v === null ? 'null' : typeof v === 'object' ? JSON.stringify(v) : String(v)
}

export function Results({ result }) {
  return <div class="stack g12" role="status">
    {result.error && <Note tone="amber">{result.error}</Note>}
    {result.warning && <Note tone="amber">{result.warning}</Note>}
    {result.targets?.map(t => <div key={t.repo} class="between wrap">
      <div><b>{t.repo || '个人默认'}</b><small>　{t.keys.join('、')}</small></div>
      <Pill tone={t.state === 'verified' ? 'green' : 'amber'}>{states[t.state] || '待核实'}</Pill>
    </div>)}
    {result.actual?.map(r => {
      const unknown = r.source === '未核实'
      const changed = unknown || value(r.value, r.key) !== value(r.expected, r.key) || r.origin !== r.source
      return <div class="stack g8 preview-item" key={r.repo + ':' + r.key}>
        <b>{r.repo} · {r.key}</b>
        <div class="line g8 wrap">
          <span class="sub">预览 {value(r.expected, r.key)} · {r.origin}</span>
          <span class={changed ? 'tinted amber' : ''}>
            当前 {unknown ? '未核实' : value(r.value, r.key) + ' · ' + r.source}
            {changed && !unknown && ' · 偏离预览'}
          </span>
        </div>
      </div>
    })}
  </div>
}

function unverified(edits, targets) {
  return Object.fromEntries(Object.entries(edits).filter(([, d]) =>
    !targets.some(t => t.state === 'verified' && t.keys.includes(d.key) &&
      t.repo === (d.layer === '个人' ? null : d.id))))
}

export function useSave(a, trial, close, selected) {
  const [outcome, show] = useState()
  const running = useRef(false)
  async function save() {
    if (running.current || !trial?.token) return
    running.current = true
    show({ pending: true, selected })
    const result = await window.loop.configApply(a.data.configId, trial.token).catch(() => null)
    running.current = false
    show({ ...(result || { error: '保存中断，结果待核实。请先刷新并核对磁盘内容。' }), token: trial.token, selected })
    if (result?.targets) a.edit(unverified(a.edits, result.targets))
    if (!result || [0, 3, 4].includes(result.code)) await a.refreshConfig()
  }
  useEffect(() => {
    if (!outcome?.token || a.data.saveId !== outcome.token) return
    const targets = a.data.recovery?.targets || a.data.lastSave
    if (!targets || (outcome.targets && !outcome.targets.some(t => t.state === 'unknown'))) return
    a.edit(unverified(a.edits, targets))
    show({ ...outcome, targets, actual: [], error: '已按当前文件重新核对保存结果。' })
  }, [a.data.configId])
  if (!outcome) return { save }
  const dismiss = () => { if (!running.current) close() }
  const retry = Object.values(a.edits).some(d => (d.layer === '登记' ? d.id : '') === outcome.selected)
  return { panel: <Dialog close={dismiss} label="保存结果" cl="preview-modal">
    <DialogTitle label={outcome.pending ? '正在保存…' : outcome.code === 0 && outcome.selected ? '本机登记已保存' : headings[outcome.code] || '保存结果待核实'} close={dismiss} />
    <div class="dialog-body stack g12">
      {outcome.pending ? '正在核对文件版本与各工程的生效值…' : <Results result={outcome} />}
      {retry && !outcome.pending && <small>保留未核实的草稿。重新试算后，请对照当前值再确认。</small>}
    </div>
    <footer class="dialog-foot">
      <Button disabled={outcome.pending} onClick={dismiss}>{retry ? '保留草稿' : '完成'}</Button>
      {retry && <Button cl="primary" disabled={outcome.pending || a.busy} onClick={async () => {
        await a.refreshConfig()
        show(null)
      }}>刷新并重新试算</Button>}
    </footer>
  </Dialog> }
}

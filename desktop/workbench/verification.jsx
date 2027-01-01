import { h, Fragment, Button, Note, Pill, useLayoutEffect, useRef, useState } from './ui.jsx'
import { CopyText } from './reader.jsx'

const errors = {
  denied: '无权读取复验依据',
  missing: '未找到该需求，请刷新',
  changed: '身份、路线或基线已变化，请刷新后重新试算',
  unavailable: '无法核算复验范围，请检查连接后刷新',
}

export function useVerification(a, i, repo) {
  const { readerId, canVerify } = a.data
  const blocked = a.demo ? '演示' : a.busy ? '正在刷新…' : a.stale ? '快照已过期，请刷新'
    : repo?.coverage === 'denied' ? errors.denied
    : errors[i.detail?.state] || (
      !canVerify || !readerId ? '当前引擎不支持复验核算，可查看原有记录'
      : repo?.coverage !== 'complete' ? '工程未查全，请刷新' : '')
  const [result, set] = useState({})
  const ticket = useRef(0)
  const draft = a.plans[i.issue] || ''
  async function read(plan = null) {
    const id = ++ticket.current
    const previous = result.current
    set(plan === null ? {} : { ...result, estimate: null, calculating: true })
    const reply = await window.loop.verification(readerId, i.issue, plan).catch(() => null)
    if (id !== ticket.current) return
    if (!reply?.current) return set({ error: errors[reply?.state] || errors.unavailable })
    if (plan !== null && JSON.stringify(previous) !== JSON.stringify(reply.current))
      return set({ error: errors.changed })
    set(reply)
  }
  useLayoutEffect(() => {
    if (!blocked) read()
    else set({ error: blocked })
    return () => { ticket.current++ }
  }, [readerId, i.issue, blocked])
  function edit(value) {
    a.setPlans(prev => ({ ...prev, [i.issue]: value }))
    if (result.estimate || result.calculating) {
      ticket.current++
      set({ ...result, estimate: null, calculating: false })
    }
  }
  return { ...result, draft, edit, preview: () => read(draft),
    message: blocked || result.error || (!result.current && '正在核对复验范围…') }
}

function summary(scope) {
  const c = scope.counts
  if (scope.gaps.length) return '复验范围未知'
  const cost = c.required === null
    ? `待合入 ${c.pending} · 实际必验待定 · 至少 ${c.minimum ?? '未知'} 项 · 最多重跑 ${c.maximum ?? '未知'} 项`
    : '业务必验 ' + c.required
  return cost + (c.pending ? ' · 复用候选 ' : ' · 可复用 ') + (c.reusable ?? '未知') +
    ' · 改动检查 ' + (c.change_checks ?? '未知')
}

export function StageVerification({ stage, stages, verification: v, jump }) {
  if (stage.id === '4') return (
    <span class="verify-step">
      {v.message || (v.current.gaps[0] ? '复验范围未知 · ' + v.current.gaps[0] : summary(v.current))}{' '}
      <button class="link" data-unit="" onClick={() => jump('')}>查看依据</button>
    </span>
  )
  if (stage.id === '5' && !stage.done && stages.some(s => s.id === '4' && !s.done))
    return <small>等待阶段 4 完成基线核对与验收</small>
  const merges = v.current?.merges.filter(m => m.unit.split('#')[0] === stage.id) || []
  return merges.map(m => (
    <button class="link verify-impact" data-unit={m.unit} key={m.unit} onClick={() => jump(m.unit)}>
      查看 {m.unit} 合入影响
    </button>
  ))
}

function Baseline({ name, sha }) {
  if (!sha) return null
  return (
    <div class="verify-sha">
      <span>{name}</span>
      <code>{sha}</code>
      <CopyText text={sha} label={'复制' + name} />
    </div>
  )
}

function Source({ rows, source, check }) {
  if (!source) return null
  if (rows === undefined) return <code>{source}</code>
  const row = rows?.find(r => r.key === source)
  if (!row || (check && !row.checks?.some(c => c.id === check)))
    return <small>{source} · {rows ? '未找到对应有效记录或检查，请刷新核对' : '来源尚未核实'}</small>
  function locate(event) {
    const log = event.currentTarget.closest('.dialog-body').querySelector('.evidence-log')
    const record = [...log.children].find(el => el.dataset.record === source)
    record.open = true
    const target = check ? [...record.children].find(el => el.dataset.check === check) : record.querySelector('summary')
    target.focus({ preventScroll: true })
    target.scrollIntoView({ block: 'center' })
  }
  return <button class="link" onClick={locate}>{source} · 评论 #{row.comment_id}</button>
}

function Impact({ merge, rows }) {
  return (
    <div class="verify-merge">
      <strong>{merge.unit} · {merge.repo}</strong>
      <p>{merge.affected === false ? '未影响本项 · ' : ''}{merge.impact}</p>
      <Baseline name="合入版本" sha={merge.sha} />
      <Source rows={rows} source={merge.receipt} />
    </div>
  )
}

function Checklist({ scope, rows, receipt, estimate = false }) {
  const { counts, items, change_checks, authorizations, pending } = scope
  const ordered = [...items.filter(r => r.decision !== '可复用'), ...items.filter(r => r.decision === '可复用')]
  return (
    <>
      {!!pending.length && <p>待合入单元 · {pending.join('、')}</p>}
      {scope.notes.map(t => <p key={t}>{t}</p>)}
      {scope.gaps.map(t => <Note key={t} tone="amber">{t}</Note>)}
      {!!counts.missing && <small>缺原实测依据 {counts.missing} 项，已计入必验范围</small>}
      {ordered.map(r => (
        <details key={r.id} data-item={r.id}>
          <summary>
            <strong>{r.id}</strong> {r.title}
            <Pill tone={r.decision === '必验' ? 'amber' : 'muted'}>
              {pending.length && r.decision === '可复用' ? '复用候选' : r.decision}
            </Pill>
            {r.missing && <small>缺原证据</small>}
            {!estimate && <span>{r.execution}</span>}
          </summary>
          <p>{r.reason}</p>
          {receipt && r.execution !== '未测' && <div>本轮检查 · <Source rows={rows} source={receipt} check={r.id} /></div>}
          {r.source && <div>原实测 · <Source rows={rows} source={r.source} check={r.id} /></div>}
          <Baseline name="原基线" sha={r.source_baseline} />
          <Baseline name="本轮基线" sha={r.baseline} />
          {r.merges.map(m => <Impact key={m.unit} merge={m} rows={rows} />)}
        </details>
      ))}
      {change_checks.map(c => (
        <details key={c.id}>
          <summary><strong>{c.id}</strong> 改动检查 · 必跑{!estimate && ' · ' + c.execution}</summary>
          {receipt && c.execution !== '未测' && <Source rows={rows} source={receipt} check={c.id} />}
          <Impact merge={{ ...c.change, impact: c.impact }} rows={rows} />
          <Baseline name="本轮基线" sha={c.baseline} />
        </details>
      ))}
      {authorizations.map(r => (
        <details key={r.source}>
          <summary>授权豁免 · {r.unit} · {r.scope}</summary>
          <p>{r.reason}</p>
          {receipt && r.execution !== '未测' && <div>本轮检查 · <Source rows={rows} source={receipt} check={r.id} /></div>}
          <Source rows={rows} source={r.source} />
          {Object.entries(r.baselines).map(([repo, sha]) => <Baseline key={repo} name={repo} sha={sha} />)}
        </details>
      ))}
    </>
  )
}

export function Verification({ verification: v, i, unit, back }) {
  const rows = i.detail?.timeline || null
  const { current, design } = v
  const panel = useRef()
  useLayoutEffect(() => {
    if (!back || !panel.current) return
    const target = panel.current.querySelector('[data-impact] summary') || panel.current
    target.focus({ preventScroll: true })
    target.scrollIntoView({ block: 'start' })
  }, [unit, current])
  return (
    <section class="verification box" ref={panel} tabIndex="-1" aria-label="复验依据">
      <div class="between wrap">
        <strong>复验依据</strong>
        {back && <button class="link" onClick={back}>返回进展</button>}
      </div>
      {v.message ? <Note>{v.message}</Note> : (
        <>
          <p>{summary(current)}</p>
          <small>计划 v{current.plan_version ?? '未知'} · {current.brief || '尚未冻结范围'}</small>
          {v.latest_receipt && <div>最近验收 · <Source rows={rows} source={v.latest_receipt} /></div>}
          <details>
            <summary>设计与各仓基线</summary>
            <p>{i.issue} · 设计 v{design.version ?? '未知'} · {design.design_hash || '未知'} · TE {design.te_hash || '未知'}</p>
            {Object.entries(current.baselines).map(([repo, sha]) => <Baseline key={repo} name={repo} sha={sha} />)}
          </details>
          <Checklist scope={current} rows={rows} receipt={v.latest_receipt} />
          {current.merges.map(m => {
            const affected = current.items.filter(r => r.merges.some(x => x.unit === m.unit && x.affected))
            const change = current.change_checks.find(c => c.change.unit === m.unit)
            return (
              <details key={m.unit} data-merge={m.unit} data-impact={unit === m.unit || undefined} open={unit === m.unit}>
                <summary>{m.unit} · {m.repo} · 合入影响</summary>
                <p>{current.gaps.length ? '影响未知，请先补证' :
                  affected.map(r => r.id).join('、') || change?.id || '本轮无关联必验项，见合入回执'}</p>
                <Baseline name="合入版本" sha={m.sha} />
                <Source rows={rows} source={m.receipt} />
              </details>
            )
          })}
        </>
      )}
    </section>
  )
}

export function Replan({ verification: v }) {
  const { estimate, draft } = v
  const field = useRef()
  const invalid = estimate?.state === 'invalid'
  useLayoutEffect(() => {
    if (!invalid) return
    const el = field.current
    const key = estimate.reasons.join(' ').match(/[a-z][a-z_0-9]*/gi)?.find(k => draft.includes(k))
    const pos = key ? draft.indexOf(key) : -1
    el.focus()
    if (pos >= 0) el.setSelectionRange(pos, pos + key.length)
  }, [estimate])
  return (
    <section class="verification box">
      <label>候选计划
        <textarea ref={field} rows="5" placeholder="粘贴含前置字段的 Markdown 或 JSON" value={draft}
          aria-invalid={invalid} onInput={e => v.edit(e.currentTarget.value)} />
      </label>
      <div class="between wrap g8">
        <small>只在本窗口保留，不提交计划</small>
        <Button cl="outline sm" disabled={!!v.message || !draft.trim() || v.calculating} onClick={v.preview}>
          {v.calculating ? '正在预估…' : '预估复验'}
        </Button>
      </div>
      {v.message && <Note>{v.message}</Note>}
      {estimate && (
        <div role="status" class="stack g8">
          <strong>{{ effective: '可生效', waiting: '尚待答复', invalid: '计划不合法' }[estimate.state]}</strong>
          {estimate.reasons.map(t => <p key={t}>{t}</p>)}
          {!invalid && <>
            <p>当前 v{v.current.plan_version ?? '未知'} · {summary(v.current)}</p>
            <p>预估 v{estimate.plan_version} · {summary(estimate)}</p>
            {!!estimate.redo.length && <p>重开阶段 · {estimate.redo.join('、')}</p>}
            <Checklist scope={estimate} estimate />
          </>}
        </div>
      )}
    </section>
  )
}

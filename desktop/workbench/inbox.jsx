import { replyKey, suspended } from './issues.js'
import {
  h,
  Fragment,
  I,
  Button,
  IconButton,
  Note,
  Empty,
  Row,
  Pill,
  Code,
  Segments,
  ProjectMark,
  usePageValue,
  useRef,
  useLayoutEffect,
  moveRow,
} from './ui.jsx'
import {
  bucket,
  inInbox,
  action,
  mainConflict,
  overviewNext,
  pendingQuestions,
  unitName,
  titleFor,
  findIssue,
  includes,
  uniqueRepo,
} from '../prototype/model.js'
import { IssueCrosslinks } from './catalog.jsx'
import { reviewSummary } from './retrospective.js'

function Ask({ a, i, q }) {
  const key = replyKey(i, q),
    saved = a.replies[key]?.expired ? null : a.replies[key],
    decision = saved?.decision || '',
    note = saved?.note || ''
  const remember = (patch) =>
    a.setReplies((prev) => {
      const copy = { ...prev },
        record = { ...saved, issue: i.issue, ...patch }
      if (!record.decision && !record.note && !record.body) delete copy[key]
      else copy[key] = record
      return copy
    })
  const choose = (decision) => remember({ decision }),
    write = (note) => remember({ note })
  const merge = q.topic === '合并主分支',
    r = a.data.repos.find((p) => p.id === i.repo)
  const body = [
    i.issue + ' · ' + q.topic,
    q.key,
    q.head,
    ...Object.entries(q.targets || {}).map(([repo, t]) => repo + ' · ' + t.base_branch + ' · ' + t.head),
    decision && '意向为「' + decision + '」',
    note,
    merge ? '请复核目标快照、检查结果和候选提交，等待我另行确认合并。' : '请先核对原提问，等我确认后再落账。',
  ]
    .filter(Boolean)
    .join('\n')
  const previewRef = useRef(null)
  const save = () => {
    remember({ body })
    requestAnimationFrame(() => previewRef.current?.scrollIntoView({ block: 'nearest' }))
  }
  return (
    <section class="stack g12">
      <div class="between">
        <h3>{q.topic || '待答问题'}</h3>
        <Pill tone="amber" icon="clock">
          等你确认
        </Pill>
      </div>
      {q.summary?.length > 440 ? (
        <div class="long-question">
          <p>{q.summary.slice(0, 220)}…</p>
          <details>
            <summary>查看完整提问</summary>
            <p>{q.summary}</p>
          </details>
        </div>
      ) : (
        <p>{q.summary || '未采集提问正文'}</p>
      )}
      {q.topic === '合并进基线' && (
        <>
          <div class="box rows">
            <Row name="需求基线">{q.pr ? 'PR / MR #' + q.pr : '请核对原提问'}</Row>
            <Row name="候选提交">
              <code>{q.head || '未采集'}</code>
            </Row>
          </div>
          <Note>合入主分支需另行确认。</Note>
        </>
      )}
      {merge && (
        <>
          <div class="rows box">
            {q.targets ? <Targets rows={q.targets} /> :
              <Row name="合入目标">{a.demo ? <code>{i.repo} · main</code> : '回原单查看目标快照'}</Row>}
            <Row name="候选版本">
              {q.pr ? 'PR / MR #' + q.pr : '原单核实'}
              {q.head && <code title={q.head}>{q.head}</code>}
            </Row>
            <Row name="改动范围">{a.demo ? '多仓校验与相关测试' : '未采集'}</Row>
            <Row name="检查结果">
              {a.demo ? (
                <Pill tone="green" icon="ok">
                  示例检查通过
                </Pill>
              ) : (
                '未采集实时检查'
              )}
            </Row>
            <Row name="合并方式">{r?.method || '请核对平台'}</Row>
          </div>
          <Note tone="amber" icon="shield">
            默认手动合入。代合需仓库允许、本次授权、目标快照一致且检查通过。
          </Note>
        </>
      )}
      {q.topic === '主干合并冲突' && <Note tone="amber">修复后须重新验证并确认候选版本。</Note>}
      {q.recommendation && (
        <div class="f13 body">
          搭档建议　<b>{q.recommendation}</b>
        </div>
      )}
      {!q.options?.length && <b class="f13">回复意向</b>}
      <div class="wrap">
        {(q.options?.length ? q.options : ['拟同意', '需补充', '拟拒绝']).map((v) => (
          <button
            aria-pressed={decision === v}
            class={'choice ' + (decision === v ? 'chosen' : '')}
            onClick={() => choose(decision === v ? '' : v)}
            key={v}
          >
            <I n={decision === v ? 'ok' : 'dot'} size={16} />
            {v}
          </button>
        ))}
      </div>
      <label class="field">
        <span>补充意见</span>
        <textarea
          value={note}
          onInput={(e) => write(e.currentTarget.value)}
          rows={3}
          placeholder="写下需要修改的范围或补充证据…"
        />
      </label>
      <div class="between wrap">
        <small>仅本窗口，不提交{merge ? '、不合并' : ''}</small>
        <Button cl="primary" disabled={!decision && !note.trim()} onClick={save}>
          生成回复草稿
        </Button>
      </div>
      {saved?.body && (
        <div ref={previewRef} aria-live="polite">
          <Code text={saved.body} caption={saved.body === body ? '当前回复草稿' : '上次生成的草稿'} />
        </div>
      )}
      {saved && (
        <div class="wrap" style={{ justifyContent: 'flex-end' }}>
          <Button cl="ghost sm" onClick={() => {
            if (confirm('放弃这条回复草稿？')) remember({ decision: '', note: '', body: '' })
          }}>
            清空回复
          </Button>
        </div>
      )}
    </section>
  )
}
function Targets({ rows }) {
  return Object.entries(rows).map(([repo, t]) => (
    <Row name={repo} key={repo}><code>{t.base_branch} · {t.head}</code></Row>
  ))
}

function Expired({ a, i }) {
  const keys = Object.keys(a.replies).filter(k => a.replies[k].expired && (!i || a.replies[k].issue === i.issue))
  if (!keys.length) return null
  function discard() {
    if (!confirm('放弃这些已失效的回复草稿？')) return
    a.setReplies(prev => Object.fromEntries(Object.entries(prev).filter(([k]) => !keys.includes(k))))
  }
  return (
    <Note tone="amber">
      {keys.length} 条回复草稿已失效，提问、目标或可见范围已变化。请核对最新记录。
      <button class="link" onClick={discard}>清理失效草稿</button>
    </Note>
  )
}

export function DecisionDetail({ a, i, change }) {
  const q = i.unanswered_asks || []
  const external = i.lifecycle === '被外部关闭'
  const blocked = external || i.blocked || !!i.blockers?.length
  return (
    <div class="stack g20">
      {i.conflict_repo && (
        <Note tone="red">主干合并冲突 · {i.conflict_repo} {i.conflict_files?.join('、')}</Note>
      )}
      {a.page !== 'inbox' && <Expired a={a} i={i} />}
      <IssueCrosslinks {...{ a, i, change }} deal />
      {!a.demo && <button class="link" onClick={() => change('evidence')}>查看提问依据与验收记录</button>}
      {blocked && (
        <section class="stack g12">
          <Note tone="red" icon="alert">
            <b>{external ? '平台已关闭，Loop 待对账' : '阻塞原因'}</b>
            {i.blockers?.length
              ? i.blockers.map((b, k) => <p key={k}>{b.summary || b.kind || '未提供原因'}</p>)
              : !external && <p>未采集阻塞详情</p>}
          </Note>
          {i.next && <p class="f13">{i.next}</p>}
          <Code caption="核查命令 · 只读" text={'loop help --issue "' + i.issue + '" --topic stuck --json'} />
          <div class="wrap">
            <Button icon="review" onClick={() => change('evidence')}>
              验收记录
            </Button>
            <Button icon="tool" onClick={() => a.go('tools', { category: '巡检与恢复' })}>
              恢复工具
            </Button>
          </div>
        </section>
      )}
      {pendingQuestions(i).map(({ question, index }) =>
        suspended(i, question) ? (
          <section class="stack g8" key={index}>
            <h3>合并主分支 · 暂缓</h3>
            <Note tone="amber" icon="shield">
              {question.drifted ? '目标提交已变化，请重新核对。' : '先处理主干冲突，再核对最新的合并提问。'}
            </Note>
            {!a.demo && <details>
              <summary>查看原提问与目标</summary>
              <p>{question.summary}</p>
              <Targets rows={question.targets || {}} />
              <p>当前目标</p>
              <Targets rows={i.targets || {}} />
            </details>}
          </section>
        ) : (
          <Ask key={replyKey(i, question)} i={i} q={question} a={a} />
        )
      )}
      {!q.length &&
        !blocked &&
        (i.waiting?.length ? (
          i.waiting.map((w, k) => (
            <Row key={k} name={'等待' + w.on}>
              {w.why || '未附说明'}
            </Row>
          ))
        ) : (
          <Empty icon="ok" title="没有待答提问" desc={overviewNext(i)} />
        ))}
      {!!i.pending_actions?.length && (
        <section>
          <h3>调度动作</h3>
          {i.pending_actions.map((w, k) => (
            <Row key={k} name={w.type || w.kind || '待执行动作'}>
              {w.unit || w.step || '—'}
            </Row>
          ))}
        </section>
      )}
      {q.length > 0 && !a.demo && (
        <Code caption="核对最新提问" text={'loop status --json --issue "' + i.issue + '"'} />
      )}
    </div>
  )
}

function Quiet({ a, gaps }) {
  const live = a.view.live.length,
    review = reviewSummary(a.data, a.view.repos)
  const noneKnown = gaps > 0 && gaps === a.view.repos.length && !a.view.issues.length
  return (
    <section class="box nothing-waiting">
      <div class="calm-inbox">
        <span class={'rest-done' + (gaps ? ' uncertain' : '')}>
          <I n={gaps ? 'cloud' : 'ok'} size={22} />
        </span>
        <h2>{noneKnown ? '当前范围的待办还不能确认' : gaps ? '已查范围内没有待办' : '没有等你处理的需求'}</h2>
      </div>
      <div class="calm-options">
        {gaps > 0 && (
          <button onClick={() => a.go('repos', { panel: 'setup', gaps: true })}>
            <I n="cloud" size={18} />
            <span class="grow">核对未查全的工程</span>
            <b>{gaps}</b>
            <I n="right" size={15} />
          </button>
        )}
        {live > 0 && (
          <button onClick={() => a.go('issues', { filter: 'all' })}>
            <I n="stack" size={18} />
            <span class="grow">查看未结束需求</span>
            <b>{live}</b>
            <I n="right" size={15} />
          </button>
        )}
        <button onClick={() => a.go('retro', { tab: '待盘点' })}>
          <I n="chart" size={18} />
          <span class="grow">查看跨需求盘点候选</span>
          <b>{review.total ?? '—'}</b>
          <I n="right" size={15} />
        </button>
      </div>
    </section>
  )
}

const hasReply = (a, i) => Object.values(a.replies).some(r => !r.expired && r.issue === i.issue)
const bodyFor = (i) => {
  const q = mainConflict(i) || i.unanswered_asks?.[0]
  if (i.conflict_repo) return '主干合并冲突 · ' + i.conflict_repo
  if (i.blocked) return i.blockers?.[0]?.summary || action(i)[3]
  return q?.summary || i.waiting?.find((w) => w.on === '用户')?.why || action(i)[3]
}
export function Inbox({ a }) {
  const priority = i => Number(!!(i.conflict_repo || mainConflict(i)))
  const list = [...a.view.todo].sort((x, y) => priority(y) - priority(x)),
    gaps = new Set([...a.view.offline, ...a.view.missing, ...a.view.uncovered]).size
  const [filter, select] = usePageValue(a, 'filter', a.opts.filter || '全部')
  const [q, search] = usePageValue(a, 'decide-q', '')
  const [key, pick] = usePageValue(a, 'decide-id', a.opts.target || '')
  const rows = list.filter(
    (i) => findIssue(i, q) || (q.trim() && !q.trim().startsWith('#') && includes(bodyFor(i), q))
  )
  const matches = (i, category) => (category === '已起草' ? hasReply(a, i) : inInbox(i, category))
  const filtered = rows.filter((i) => matches(i, filter))
  const overlap = rows.filter((i) => matches(i, '待确认') && matches(i, '有阻塞')).length
  const chosen = filtered.find((i) => i.issue === key) || filtered[0]
  const categories = ['全部', '待确认', '有阻塞']
  if (list.some((i) => hasReply(a, i)) || filter === '已起草') categories.push('已起草')
  const detail = useRef(null),
    menu = useRef(null)
  useLayoutEffect(() => {
    const el = menu.current?.querySelector('[aria-pressed="true"]')
    if (el) {
      const container = menu.current
      const bounds = container.getBoundingClientRect(),
        box = el.getBoundingClientRect()
      if (box.top < bounds.top || box.bottom > bounds.bottom) container.scrollTop = el.offsetTop - 8
    }
    if (detail.current && chosen && a.returning)
      detail.current.scrollTop = a.values['waiting-y-' + chosen.issue] || 0
  }, [chosen])
  if (!list.length) return <><Expired a={a} /><Quiet {...{ a, gaps }} /></>
  const editTab = (tab) => a.open(chosen, tab)
  const choose = (i) => {
    pick(i.issue)
    if (matchMedia('(max-width:780px)').matches)
      requestAnimationFrame(() => detail.current?.scrollIntoView({ block: 'start' }))
  }
  return (
    <div class="stack g12 inbox-page">
      <Expired a={a} />
      <div class="between wrap g12">
        <Segments
          label="待办分类"
          value={filter}
          values={categories.map((name) => [name, name + ' ' + rows.filter((i) => matches(i, name)).length])}
          onChange={select}
        />
        {list.length > 5 || q ? (
          <label class="inputWithI">
            <I n="search" size={16} />
            <input
              type="search"
              value={q}
              aria-label="搜索待办"
              placeholder="查需求、问题或工程"
              onInput={(e) => search(e.currentTarget.value)}
            />
          </label>
        ) : null}
        {overlap > 0 && <small>{overlap} 条既待确认又受阻</small>}
      </div>
      {!chosen ? (
        <Empty icon={q ? 'search' : 'ok'} title={q ? '没有匹配的待办' : '当前没有此类待办'}>
          <Button
            cl="outline"
            onClick={() => {
              select('全部')
              search('')
            }}
          >
            查看全部待办
          </Button>
        </Empty>
      ) : (
        <div class="inbox-grid">
          <div
            class="box need-list"
            ref={menu}
            onKeyDown={(e) => moveRow(e, 'button', true)}
            role="group"
            aria-label="需处理的需求"
          >
            {filtered.map((i) => {
              const [verb, tone, symbol] = action(i)
              const count = i.unanswered_asks?.length
              return (
                <button aria-pressed={i === chosen} key={i.issue} title={i.title} onClick={() => choose(i)}>
                  <span class="between">
                    <span class="line g8 grow">
                      <ProjectMark id={i.repo} size={21} />
                      <small class="clip">{titleFor(i)}</small>
                    </span>
                    {hasReply(a, i) ? (
                      <Pill tone="muted" icon="edit">
                        有草稿
                      </Pill>
                    ) : (
                      <small>{unitName(i) || i.lifecycle}</small>
                    )}
                  </span>
                  <b>{i.title}</b>
                  <span class="need-line">{bodyFor(i)}</span>
                  <span class={'line tinted ' + tone}>
                    <I n={symbol} size={14} />
                    {verb}
                    {count > 1 && <small>共 {count} 个问题</small>}
                  </span>
                </button>
              )
            })}
          </div>
          <div
            class="box need-detail"
            ref={detail}
            key={chosen.issue}
            onScroll={(e) => {
              a.values['waiting-y-' + chosen.issue] = e.currentTarget.scrollTop
            }}
          >
            <div class="between g12 need-title">
              <div class="stack g4 grow">
                <span class="f13 sub">
                  {uniqueRepo(a.data, chosen.repo)} #{chosen.number} · {unitName(chosen) || chosen.lifecycle}
                </span>
                <h2>{chosen.title}</h2>
              </div>
              <Button cl="outline sm" icon="upRight" onClick={() => editTab('summary')}>
                进展详情
              </Button>
            </div>
            <DecisionDetail a={a} i={chosen} change={editTab} />
          </div>
        </div>
      )}
    </div>
  )
}

import { useVerification, StageVerification, Verification, Replan } from './verification.jsx'
import { followView } from './follow.js'
import { BodySearch, searchable, useDocument } from './documents.jsx'
import { Preview as InitPreview } from './preview.jsx'
import { NoteDraft } from './review.jsx'
import { planEvidence } from './scope.js'
import { DecisionDetail } from './inbox.jsx'
import { IssueCrosslinks } from './catalog.jsx'
import { DesignText } from './reader.jsx'
import {
  h,
  Fragment,
  I,
  IconButton,
  Logo,
  ProjectMark,
  Button,
  ButtonSelect,
  Segments,
  Dialog,
  DialogTitle,
  Note,
  Empty,
  Code,
  Row,
  Pill,
  useEffect,
  useLayoutEffect,
  useState,
  useRef,
} from './ui.jsx'
import {
  short,
  uniqueRepo,
  bucket,
  buckets,
  scoped,
  scopeOptions,
  includes,
  findIssue,
  titleFor,
  tag,
  completed,
  action,
  attention,
  unitName,
  observationGap,
  overviewNext,
  mainConflict,
  pendingQuestions,
  sessionText,
  duration,
  usd,
} from '../prototype/model.js'
import { deltaLine } from './overview.js'
import { digest, changesIn } from './brief.js'
import { State, Track } from './board.jsx'
import { MetricRows, commands, ToolBody, SessionCandidate } from './ops.jsx'
import { configItems, ConfigEdit, Preview, searchSetting } from './settings.jsx'
import { discover } from './discover.js'

const ids = { 裁决: 'ruling', 复盘: 'retro', 阶段: 'stage', 修复: 'fix_batch' }
function FollowRecords({ a, i, action }) {
  const message = useDocument(a, i)
  if (message) return <Note>{message}</Note>
  const rows = i.detail?.timeline?.filter(r => r.kind === 'follow' && r.action === action) || []
  if (!rows.length) return <small>未读取到对应的正式记录，请刷新核对。</small>
  return (
    <section class="stack g8 evidence-log">
      {rows.map(r => (
        <article key={r.key}>
          <small>{r.group} · {r.at} {r.priority === 'high' && <Pill tone="amber">高优</Pill>}</small>
          {r.commitment && <p>{r.commitment}</p>}
          {r.items?.map((item, n) => <p key={n}>{item}</p>)}
          <p>{r.text}</p>
        </article>
      ))}
    </section>
  )
}

function FollowDetail({ a, i }) {
  const [record, select] = useState('')
  const f = followView(i, a.stale)
  return (
    <>
      <div class="rows box">
        <Row name={f.group} sub={['本次选择 ' + f.requested, f.attempt].filter(Boolean).join(' · ')}>{f.state}</Row>
        {f.reason && <Row name="核实情况">{f.reason}</Row>}
        <Row name="本单累计">
          <Button cl="sm" onClick={() => select('摘要')}>摘要记录 {f.summaries}</Button>
          <Button cl="sm" onClick={() => select('新承诺')}>承诺记录 {f.commitments}</Button>
        </Row>
      </div>
      {record && <FollowRecords a={a} i={i} action={record} />}
    </>
  )
}

function Timeline({ i, verification, jump }) {
  return (
    <div class="timeline">
      {i.stages?.map((s, j) => (
        <div key={s.id} class={'step ' + (s.done ? 'done' : s.current ? 'here' : '')}>
          <span class="step-ic">
            {s.done ? <I n="check" stroke={2.4} size={13} /> : s.current ? <span /> : null}
          </span>
          <span class="grow">
            <b>{s.name}</b>
            <small>
              阶段 {s.id}
              {s.attempts > 1 ? ' · 第 ' + s.attempts + ' 次' : ''}
              {s.redo_cutoff ? ' · 已划定重做范围' : ''}
            </small>
            {verification && <StageVerification stage={s} stages={i.stages} verification={verification} jump={jump} />}
          </span>
          {s.current && !s.done ? (
            <Pill tone="blue">{bucket(i) === 'paused' ? '挂起' : '当前阶段'}</Pill>
          ) : (
            <small>{s.done ? '已完成' : bucket(i) === 'ended' ? '未完成' : '尚未完成'}</small>
          )}
        </div>
      ))}
    </div>
  )
}
function Evidence({ i, a, verification, unit, back }) {
  const message = useDocument(a, i)
  const h1 = i.history || {},
    merged = h1.merged_prs || []
  return (
    <div class="stack">
      <h3>审稿与复测</h3>
      {!a.demo && <Verification {...{ verification, i, unit, back }} />}
      <div class="rows box">
        <Row name="独立审稿">
          {h1.review_rounds ?? '—'} 轮 · {h1.review_blocking_rounds ?? '—'} 轮有阻塞
        </Row>
        <Row name="重开次数">{h1.reopen_count ?? '未提供'}</Row>
        <Row name="未结问题">{i.open_problems?.length ?? '未提供'}</Row>
        {i.open_problems?.map((p) => (
          <Row key={p.pid} name={p.pid}>
            {p.triage} · {p.state}
          </Row>
        ))}
        <Row name="裁决次数">{h1.rulings_count ?? '未提供'}</Row>
        <Row name="收尾结果">{i.closed?.result || '暂无收尾记录'}</Row>
      </div>
      <h3>合并与发布</h3>
      <div class="rows box">
        <Row name="已合需求基线">{merged.length} 条记录</Row>
        {merged.map((p, k) => (
          <Row
            key={k}
            name={p.pr ? 'PR / MR #' + p.pr : '合并记录 ' + (k + 1)}
            sub={(p.repo || i.repo) + (p.base_branch ? ' · ' + p.base_branch : '')}
          >
            <code>{p.head?.slice(0, 10) || p.unit || ''}</code>
            {verification.current?.merges.some(m => m.unit === p.unit_attempt) && (
              <button class="link" onClick={e => {
                const records = e.currentTarget.closest('.dialog-body').querySelectorAll('[data-merge]')
                const record = [...records].find(el => el.dataset.merge === p.unit_attempt)
                record.open = true
                record.querySelector('summary').focus()
              }}>查看 {p.unit_attempt} 影响</button>
            )}
          </Row>
        ))}
        <Row name="主分支落盘">需回读主干历史</Row>
        <Row name="上线部署">需核对发布记录</Row>
        <Row name="用户验收">需用户确认记录</Row>
      </div>
      <Note>阶段 5 核对上线准备。主分支合并、部署和用户验收各有独立记录。</Note>
      {!a.demo && (
        <section class="stack g8 evidence-log">
          <h3>有效记录 · {i.issue}</h3>
          {i.conflict_repo && <Note tone="red">主干合并冲突 · {i.conflict_repo} {i.conflict_files.join('、')}</Note>}
          {message || i.detail.timeline.map(r => (
            <details key={r.key} data-record={r.key}>
              <summary>{r.key} · {r.at} · 评论 #{r.comment_id}</summary>
              <p>{r.text}</p>
              {Array.isArray(r.checks) && r.checks.map(c => (
                <p key={c.id} tabIndex="-1" data-check={c.id}>{String(c.id)} · {c.ok ? '通过' : '未通过'} · {String(c.evidence)}</p>
              ))}
              {r.conflict_repo && <p>冲突仓库 · {r.conflict_repo} {r.conflict_files?.join('、')}</p>}
            </details>
          ))}
        </section>
      )}
      <h3>耗时与成本</h3>
      <MetricRows i={i} />
    </div>
  )
}
function RouteEvidence({ a, p, plan }) {
  const rows = planEvidence(p, plan)
  const compared = rows.filter((v) => v.comparable),
    first = compared.find((r) => r.changed) || compared[0]
  return (
    <>
      {rows.map((r) => (
        <Row
          key={r.key}
          name={r.label}
          sub={r.changed ? r.tier + '档现在试算为' + r.now + ' · 来自' + r.origin : null}
        >
          {r.used}
        </Row>
      ))}
      {first && (
        <Row name="当前配置" sub="试算新路线，已有安排不变">
          <button
            class="link"
            onClick={() =>
              a.choose('r:' + p.id, 'settings', { tab: '确认与流程', tier: first.tier, highlight: first.key })
            }
          >
            对照{first.tier}档流程 <I n="right" size={14} />
          </button>
        </Row>
      )}
    </>
  )
}
export function Issue({ a, i, tab: initial, close, readTerm }) {
  const [tab, change] = useState(initial || 'summary'),
    [request, edit] = useState(''),
    q = i.unanswered_asks || [],
    stages = i.stages || []
  useLayoutEffect(() => {
    a.values.drawerTab = tab
  }, [a.values, tab])
  const p = a.data.repos.find((r) => r.id === i.repo)
  const verification = useVerification(a, i, p)
  const body = useRef()
  const origin = useRef()
  function jump(unit) {
    origin.current = { unit, top: body.current.scrollTop }
    change('evidence')
  }
  useLayoutEffect(() => {
    if (tab !== 'summary' || !origin.current) return
    const { unit, top } = origin.current
    const target = [...body.current.querySelectorAll('.timeline button')].find(b => b.dataset.unit === unit)
    body.current.scrollTop = top
    target?.focus({ preventScroll: true })
    origin.current = null
  }, [tab])
  const hostOnly = a.data.observation?.occupied.filter(s => s.issue === i.issue && s.host_only) || []
  const panes = [
    ['summary', '进展'],
    ['design', i.design ? '需求设计' : '需求原文'],
    ['deal', '待办' + (q.length ? ' ' + q.length : '')],
    ['activity', '会话'],
    ['evidence', '验收与合并'],
  ]
  const controls =
    bucket(i) === 'ended'
      ? []
      : bucket(i) === 'queue'
      ? ['规划路线']
      : bucket(i) === 'planned'
      ? ['核对开工条件']
      : bucket(i) === 'paused'
      ? ['核对恢复条件']
      : bucket(i) === 'external'
      ? ['核对外部关单']
      : ['评估暂停', '重新规划', '申请降档']
  return (
    <Dialog
      drawer
      cl={tab === 'design' ? 'reading-drawer' : ''}
      label={'需求详情 · ' + i.title}
      close={close}
    >
      <DialogTitle label="需求详情" close={close}>
        <button
          class="quiet"
          onClick={() => a.choose('r:' + i.repo, 'settings', { tab: '总览', repo: i.repo })}
        >
          <I n="tune" size={15} />
          工程配置
        </button>
      </DialogTitle>
      <div class="drawer-identity">
        <div class="flex f13 sub g8">
          <ProjectMark id={i.repo} size={22} />
          <span class="clip" title={i.issue}>
            {titleFor(i)}
          </span>
          {i.plan?.tier && <span>· {i.plan.tier}</span>}
          <span class="end">
            <State i={i} />
          </span>
        </div>
        <h2>{i.title}</h2>
      </div>
      <div class="tabs drawer-tabs">
        {panes.map(([v, t]) => (
          <button key={v} aria-pressed={tab === v} onClick={() => change(v)}>
            {t}
          </button>
        ))}
      </div>
      <div class="dialog-body" ref={body} key={tab}>
        {tab === 'design' && <DesignText a={a} i={i} readTerm={readTerm} />}
        {tab === 'summary' && (
          <div class="stack g20">
            {i.goal && <p class="f13">{i.goal}</p>}
            <div class={'next-box ' + (i.blocked ? 'red' : attention(i) ? 'amber' : 'blue')}>
              <b>{attention(i) ? action(i)[0] : '下一步'}</b>
              <p>{overviewNext(i)}</p>
              {!attention(i) && observationGap(i) && (
                <button class="link" onClick={() => change('activity')}>
                  核对会话 <I n="arrow" size={14} />
                </button>
              )}
              {attention(i) && (
                <button class="link" onClick={() => change('deal')}>
                  查看待办
                  <I n="arrow" size={14} />
                </button>
              )}
            </div>
            <IssueCrosslinks {...{ a, i, change }} />
            {i.current_unit &&
              !stages.some(
                (s) =>
                  s.current &&
                  i.current_unit.kind === 'stage' &&
                  s.id === i.current_unit.id &&
                  s.name === unitName(i) &&
                  s.attempts === i.current_unit.attempt
              ) && (
                <div class="between f13">
                  <span class="sub">当前任务</span>
                  <b>
                    {unitName(i)}
                    {i.current_unit.attempt > 1 ? ' · 第 ' + i.current_unit.attempt + ' 次' : ''}
                  </b>
                </div>
              )}
            <section>
              <div class="between">
                <h3>推进路线 {i.plan?.version ? '· v' + i.plan.version : ''}</h3>
                {stages.length > 0 && (
                  <small>
                    已完成 {completed(i)} / {stages.length} 个阶段
                  </small>
                )}
              </div>
              {stages.length ? (
                <Timeline i={i} verification={!a.demo && verification} jump={jump} />
              ) : (
                <div class="mt8 sub f13">{i.plan ? '未提供阶段明细' : '尚未记录路线'}</div>
              )}
            </section>
            <div class="rule">
              <Row name="需求主仓">{i.repo}</Row>
              {i.repos?.length > 1 && (
                <Row name="参与仓">{i.repos.filter((r) => r !== i.repo).join(' · ')}</Row>
              )}
              <Row name="生命周期">{i.lifecycle}</Row>
              <Row name={i.design ? '需求设计' : '需求原文'}>
                <button class="link" onClick={() => change('design')}>
                  {i.design
                    ? 'v' + i.design.version + (i.design.baseline_established ? ' · 基准已建立' : '')
                    : i.requestText || a.reader
                    ? '查看原文'
                    : '未记录'}{' '}
                  <I n="right" size={14} />
                </button>
              </Row>
              {i.plan && <RouteEvidence a={a} p={p} plan={i.plan} />}
            </div>
            <Code caption="查询原单状态 · 只读" text={'loop status --issue "' + i.issue + '" --json'} />
            {controls.length > 0 && (
              <>
                <h3>拟定下一步</h3>
                <div class="wrap">
                  {controls.map((t) => (
                    <Button
                      cl={request === t ? 'plain' : 'outline'}
                      key={t}
                      onClick={() => edit(request === t ? '' : t)}
                    >
                      {t}
                    </Button>
                  ))}
                </div>
                {request === '重新规划' && !a.demo && <Replan verification={verification} />}
                {request && (
                  <Code
                    caption="协作草稿"
                    text={
                      '请为 ' +
                      i.issue +
                      ' ' +
                      request +
                      '，先列出影响、前提和需要我确认的事项，保留当前记录。'
                    }
                  />
                )}
              </>
            )}
          </div>
        )}
        {tab === 'deal' && <DecisionDetail {...{ a, i, change }} />}
        {tab === 'activity' && (
          <div class="stack">
            <h3>群跟进</h3>
            <FollowDetail key={i.issue} a={a} i={i} />
            <div class="between wrap g8">
              <h3>当前会话</h3>
              {!!i.active_sessions?.length && <span class="f13 sub">实际调用模型未采集</span>}
            </div>
            {hostOnly.map(s => (
              <Row key={s.unit + '#' + s.attempt} name={s.unit + ' · 第 ' + s.attempt + ' 次'} sub="台账无对应未停记录">
                <Pill tone="amber">仅宿主占用</Pill>
              </Row>
            ))}
            {i.active_sessions?.length ? (
              i.active_sessions.map((s, k) => {
                const [label, tone] = sessionText(s, i.run === 'off')
                return (
                  <div class="box rows" key={k}>
                    <Row
                      name={[...new Set([s.session, s.unit].filter(Boolean))].join(' · ')}
                      sub={s.attempt ? '第 ' + s.attempt + ' 次' : null}
                    >
                      <Pill tone={tone}>{label}</Pill>
                    </Row>
                    <Row name="Loop 记录">
                      {{
                        running: a.data.observation ? '未停' : '运行中',
                        delivered_unstopped: '已交回待停',
                        inflight_delivered: '回执在途',
                      }[s.git_state] || '未知'}
                    </Row>
                    <Row name="本次采集">
                      {{ running: '运行中', exited: '已退出', missing: '未找到会话', unknown: '状态未知' }[
                        s.host_state
                      ] || '未知'}
                    </Row>
                    <Row name="当前角色配置">
                      <SessionCandidate a={a} s={s} repo={i.repo} detail />
                    </Row>
                  </div>
                )
              })
            ) : (
              !hostOnly.length && <Empty title="当前没有会话" />
            )}
            <Code text={'loop where --issue "' + i.issue + '"'} caption="查看工作目录、角色与未停简报" />
          </div>
        )}
        {tab === 'evidence' && <Evidence i={i} a={a} verification={verification}
          unit={origin.current?.unit} back={origin.current && (() => change('summary'))} />}
      </div>
    </Dialog>
  )
}
function NewIssue({ a, existing, seed, close }) {
  const [form, set] = useState(
    existing || {
      repo: seed?.repo || (!seed && a.view.repos.length === 1 ? a.view.repos[0]?.id : ''),
      title: seed?.title || '',
      from: seed?.from,
      caption: seed?.caption,
      tier: '定型',
      goal: seed?.goal || '',
      accept: '',
      issue: 'local-' + Date.now(),
      draft: true,
    }
  )
  const nameInput = useRef(null),
    [repoError, warnRepo] = useState(false)
  const update = (k) => (v) => {
      set({ ...form, [k]: v })
      if (k === 'title' && v.trim()) err('')
      if (k === 'repo' && v) warnRepo(false)
      remove(false)
      warning(false)
    },
    text = (k) => (e) => update(k)(e.currentTarget.value)
  const [error, err] = useState('')
  function save() {
    if (!form.title.trim()) {
      err('填写需求标题后才能保存。')
      nameInput.current?.focus()
      return
    }
    if (!form.repo || !a.data.repos.some((p) => p.id === form.repo)) {
      warnRepo(true)
      nameInput.current?.closest('dialog')?.querySelector('select[aria-label="主仓"]')?.focus()
      return
    }
    const item = { ...form, title: form.title.trim(), plan: { tier: form.tier } }
    a.setDrafts([item, ...a.drafts.filter((i) => i.issue !== item.issue)])
    a.choose(a.view.repos.some((p) => p.id === item.repo) ? a.scope : '*', 'issues', {
      filter: 'draft',
      savedDraft: item.issue,
    })
    a.notify('已存到当前窗口的本地草稿')
  }
  const [removing, remove] = useState(false)
  const current = useRef(form),
    [warn, warning] = useState(false)
  const dismiss = () => {
    if (JSON.stringify(form) !== JSON.stringify(current.current) && !warn) warning(true)
    else close()
  }
  return (
    <Dialog label="需求草稿" close={dismiss}>
      <DialogTitle close={dismiss} label={existing ? '编辑需求草稿' : seed ? '起草改进需求' : '新建需求'} />
      <div class="dialog-body stack">
        {form.caption && <div class="f13 sub">{form.caption}</div>}
        <div class="field">
          <label for="draft-name">需求标题</label>
          <input
            data-first
            id="draft-name"
            ref={nameInput}
            aria-invalid={Boolean(error)}
            aria-describedby={error ? 'draft-error' : undefined}
            maxLength={120}
            value={form.title}
            onInput={text('title')}
            placeholder="希望解决什么问题？"
          />
          {error && (
            <small id="draft-error" class="tinted red" role="alert">
              {error}
            </small>
          )}
        </div>
        <div class="grid2">
          <div class="field">
            <span>主仓</span>
            <ButtonSelect
              label="主仓"
              value={form.repo}
              onChange={update('repo')}
              options={[['', '选择主仓'], ...a.data.repos.map((p) => [p.id, uniqueRepo(a.data, p.id)])]}
            />
            {repoError && (
              <small class="tinted red" role="alert">
                请先选择需求归属的工程。
              </small>
            )}
          </div>
          <div class="field">
            <span>推进档位</span>
            <Segments
              values={['直行', '定型', '实证'].map((t) => [t, t])}
              label="推进档位"
              value={form.tier}
              onChange={update('tier')}
            />
          </div>
        </div>
        <Note>
          {
            {
              直行: '范围明确、风险可控，按清楚的测试期望直接交付。',
              定型: '先确认设计与测试期望，适合需要拆分阶段或跨仓的需求。',
              实证: '关键架构或范围高度不确定，增加实跑证据与独立复核。',
            }[form.tier]
          }
        </Note>
        <label class="field">
          目标与范围
          <textarea value={form.goal} onInput={text('goal')} placeholder="谁在什么场景下，需要完成什么？" />
        </label>
        <label class="field">
          验收条件
          <textarea value={form.accept} onInput={text('accept')} placeholder="如何判断这项需求做完了？" />
        </label>
        {form.title.trim() && form.repo && (
          <Code
            caption="可复制的需求简报"
            text={[
              '主仓 ' + form.repo,
              form.title,
              '建议档位 ' + form.tier,
              form.caption,
              form.goal,
              form.accept && '验收条件\n' + form.accept,
              '请先预览方案，等待确认后再建单。',
            ]
              .filter(Boolean)
              .join('\n')}
          />
        )}
        {warn && <Note tone="amber">草稿尚未保存。再次关闭会放弃本次编辑。</Note>}
      </div>
      <footer class="dialog-foot">
        {existing ? (
          <Button
            cl="danger"
            onClick={() => {
              if (!removing) return remove(true)
              a.setDrafts(a.drafts.filter((i) => i.issue !== form.issue))
              close()
            }}
          >
            {removing ? '确认移除' : '移除草稿'}
          </Button>
        ) : (
          <small>只保留在当前窗口，不在平台建单</small>
        )}
        <Button cl="ghost" onClick={dismiss}>
          {warn ? '放弃编辑' : '取消'}
        </Button>
        <Button cl="primary" onClick={save}>
          保存草稿
        </Button>
      </footer>
    </Dialog>
  )
}

function Search({ a, scopeOnly, close, trigger, initial, settingsOnly, resume }) {
  const [q, search] = useState(resume?.q || initial || ''),
    [at, set] = useState(resume?.at || 0),
    r = useRef(null)
  const [everywhere, expand] = useState(resume?.everywhere || false)
  const [category, filter] = useState(resume?.category || 'all')
  useLayoutEffect(() => { if (resume) r.current.scrollTop = resume.y }, [])
  const kind = scopeOnly ? 'scope' : settingsOnly ? 'settings' : 'all'
  const scope = scopeOptions(a.data).find(([k]) => k === a.scope)?.[1] || '当前范围'
  const cache = useRef(null)
  const key = JSON.stringify([q, everywhere, a.scope, kind])
  if (cache.current?.key !== key || cache.current.data !== a.data)
    cache.current = {
      key,
      data: a.data,
      ...discover(
        { ...a, scope: everywhere ? '*' : a.scope },
        q.trim(),
        kind,
        configItems,
        searchSetting,
        commands
      ),
    }
  const { context, results } = cache.current
  const term = context.terms.join(' ')
  const searching = !a.demo && kind === 'all' && ['all', 'text'].includes(category) && searchable(term)
  const groups = settingsOnly
    ? [
        ['all', '全部'],
        ['settings', '配置项'],
        ['text', '原文'],
      ]
    : [
        ['all', '全部'],
        ['issues', '需求'],
        ['settings', '配置'],
        ['text', '正文'],
        ['actions', '操作'],
      ]
  const groupBy = (cat) => (cat === 'all' ? results : results.filter((row) => row.group === cat))
  const hits = groupBy(category)
  const choose = (idx) => {
    const row = hits[idx]
    if (!row) return
    if (row.switch) return a.choose(row.scope)
    if (row.i) return a.open(row.i, row.tab, row.term, { q, at: idx, everywhere, category, y: r.current.scrollTop })
    if (['new', 'appearance', 'tool', 'digest'].includes(row.page))
      return a.modal(row.page, { ...row.options, scope: row.scope })
    a.choose(row.scope, row.page, row.options || {}, true)
  }
  const reset = (to = 'all') => {
    filter(to)
    set(0)
    r.current.scrollTop = 0
    r.current.closest('dialog,.dialog,.search-dialog')?.querySelector('.searchbox input')?.focus()
  }
  function handle(e) {
    if (e.isComposing || e.keyCode === 229 || !hits.length) return
    if (e.key === 'Enter') {
      e.preventDefault()
      choose(at)
    }
    if (['ArrowDown', 'ArrowUp'].includes(e.key)) {
      e.preventDefault()
      const n = (at + hits.length + (e.key === 'ArrowDown' ? 1 : -1)) % hits.length
      set(n)
      r.current?.children[n]?.scrollIntoView({ block: 'nearest' })
    }
  }
  return (
    <Dialog
      close={close}
      trigger={trigger}
      label={scopeOnly ? '切换范围' : settingsOnly ? '查找配置' : '全局搜索'}
      cl={'search-dialog' + (!scopeOnly ? ' discover' : '')}
    >
      <div class="searchbox">
        <I n="search" size={19} />
        <input
          role="combobox"
          aria-expanded="true"
          aria-controls="search-results"
          aria-activedescendant={hits.length ? 'hit-' + at : undefined}
          data-first
          aria-label="搜索内容"
          placeholder={
            scopeOnly
              ? '查找工程或工程组'
              : settingsOnly
              ? '搜模型名称、用途、偏好、字段或提示词'
              : '搜需求、正文、配置，或输入「还没做」'
          }
          value={q}
          onInput={(e) => {
            search(e.currentTarget.value)
            reset(e.currentTarget.value.trim() ? category : 'all')
          }}
          onKeyDown={handle}
          autoComplete="off"
        />
        <button onClick={close} aria-label="关闭搜索">
          <kbd>Esc</kbd>
        </button>
      </div>
      <div class="search-caption between wrap">
        <span role="status">
          {scopeOnly
            ? a.page === 'settings'
              ? '查看范围 · 修改对象另选'
              : '查看范围 · ' + scope
            : (q.trim() ? '找到 ' + hits.length + ' 项' : settingsOnly ? '常用设置' : '快捷入口') +
              ' · ' +
              (context?.scope?.startsWith('r:')
                ? uniqueRepo(a.data, context.scope.slice(2))
                : everywhere
                ? '全部工程'
                : scope)}
        </span>
        {!scopeOnly && !context?.specific && a.scope !== '*' && (
          <button
            class="link"
            onClick={() => {
              expand(!everywhere)
              reset(category)
            }}
          >
            {everywhere ? '返回当前范围' : '在全部工程中查找'}
          </button>
        )}
      </div>
      {!scopeOnly && q.trim() && (
        <div class="hit-groups" role="group" aria-label="搜索分类">
          {groups.map(([cat, title]) => (
            <button key={cat} aria-pressed={category === cat} onClick={() => reset(cat)}>
              {title}
              <small>{groupBy(cat).length}</small>
            </button>
          ))}
        </div>
      )}
      {!scopeOnly && a.data.configId && !a.data.library && !a.data.configError && <small>正在读取配置原文…</small>}
      {!scopeOnly && a.data.configError && <small>{a.data.configError}</small>}
      {!scopeOnly && !settingsOnly && a.data.retroId && !a.data.retro && <small>正在读取复盘资料…</small>}
      {!scopeOnly && !settingsOnly && a.data.retro?.error && <small>{a.data.retro.error}</small>}
      {searching && <BodySearch key={key} reader={a.reader} view={context.view} term={term} />}
      <div ref={r} id="search-results" role="listbox" aria-label="搜索结果" class="search-results">
        {hits.map((hit, k) => (
          <button
            id={'hit-' + k}
            role="option"
            aria-selected={at === k}
            key={hit.title + hit.meta + k}
            class={at === k ? 'on' : ''}
            onClick={() => choose(k)}
            tabIndex={-1}
            onMouseMove={() => set(k)}
          >
            {hit.id ? <ProjectMark id={hit.id} size={23} /> : <I n={hit.icon} size={18} />}
            <span class="grow clip result-label" title={hit.repo ? hit.title + ' · ' + hit.repo : hit.title}>
              {hit.title}
              {hit.repo && <small class="clip">{hit.repo}</small>}
            </span>
            <small class={'clip ' + (hit.options && !hit.repo ? 'search-overview' : '')} title={hit.meta}>
              {hit.meta}
            </small>
          </button>
        ))}
        {!hits.length && (
          <Empty
            icon="search"
            title={searching ? '已检索范围内暂无匹配' : '没有匹配结果'}
            desc={
              results.length
                ? '其他分类还有匹配的结果。'
                : '核对工程范围或换个关键词。搜索原文至少需要两个字符。'
            }
          >
            {results.length > 0 ? (
              <Button cl="outline" onClick={() => reset()}>
                查看全部 {results.length} 项
              </Button>
            ) : !scopeOnly ? (
              <div class="wrap g8 suggest-query" aria-label="常用查找">
                {(settingsOnly
                  ? ['我配置了什么', '模型', '巡检间隔', '个人偏好原文']
                  : ['还没做', '谁在等我', '我的模型', '待复盘']
                ).map((s) => (
                  <button
                    class="choice"
                    key={s}
                    onClick={() => {
                      search(s)
                      reset()
                    }}
                  >
                    {s}
                  </button>
                ))}
              </div>
            ) : null}
          </Empty>
        )}
      </div>
      <div class="search-hint">
        <kbd>↑</kbd>
        <kbd>↓</kbd> 选择 <kbd>Enter</kbd> 打开{' '}
        {kind === 'all' && !q.trim() && <span class="end">#编号 设计　直达原文</span>}
      </div>
    </Dialog>
  )
}
function Delta({ a, delta }) {
  // Some desktop browsers do not focus a button on pointer activation.
  const follow = (open) => (event) => {
    event.currentTarget.focus({ preventScroll: true })
    open()
  }
  if (!delta || !delta.compared.length)
    return (
      <Empty
        icon="clock"
        title="尚无可比较的两次快照"
        desc="下次在同一目录刷新后，这里会比较两次都已查全的工程。"
      />
    )
  const ref = delta.at ? new Date(delta.at).toLocaleString('zh-CN') : '上次示例快照'
  return (
    <div class="stack">
      <div class="line f13 sub">
        <I n="clock" size={15} />
        对比 {ref} · {delta.compared.length} 个工程两次均已查全
      </div>
      {!delta.size && !delta.unseen.length && <Empty icon="ok" title="所比较的进度和偏好没有可见变化" />}
      {delta.issues.length > 0 && (
        <section class="stack g8">
          <h3>
            需求 <span class="count">{delta.issues.length}</span>
          </h3>
          <div class="rows box">
            {delta.issues.map(({ kind, fields, before, i }) => {
              const { path, status } = deltaLine({ kind, fields, before, i })
              return (
                <div class="ruleRow" key={i.issue}>
                  <button class="fieldline" onClick={follow(() => a.open(i))}>
                    <ProjectMark id={i.repo} size={26} />
                    <span class="grow">
                      <b>{i.title}</b>
                      <small>
                        {titleFor(i)}　{path}
                      </small>
                    </span>
                    <span class="delta-tag">{status}</span>
                    <I n="right" size={15} />
                  </button>
                </div>
              )
            })}
          </div>
        </section>
      )}
      {delta.config.length > 0 && (
        <section class="stack g8">
          <h3>
            生效配置与来源 <span class="count">{delta.config.length}</span>
          </h3>
          <div class="rows box">
            {delta.config.map(({ repo, key }) => {
              const f = configItems.find((field) => field.key === key)
              return (
                <div class="ruleRow" key={repo + key}>
                  <button
                    class="fieldline"
                    onClick={follow(() =>
                      a.go('settings', { tab: f?.tab || '文件与覆盖', highlight: f?.key, repo })
                    )}
                  >
                    <ProjectMark id={repo} size={26} />
                    <span class="grow">
                      <b>{f?.label || key}</b>
                      <small>
                        {uniqueRepo(a.data, repo)}　{key}
                      </small>
                    </span>
                    <I n="right" size={15} />
                  </button>
                </div>
              )
            })}
          </div>
        </section>
      )}
      {delta.unseen.length > 0 && (
        <Note tone="amber">
          上次未结束、本次未见的需求有{' '}
          {delta.unseen.map(([id, n]) => uniqueRepo(a.data, id) + ' ' + n + ' 项').join('、')}
          。仅凭缺失不能判定收尾，请核对包含历史的快照。
        </Note>
      )}
      <small>
        只对比两次可见的记录。“本次新见”表示上次没有这条需求。切换站点或负责人后，请先刷新一次建立新基准。
      </small>
    </div>
  )
}
function Digest({ a, close, initial }) {
  const [mode, set] = useState(initial || 'all'),
    delta = changesIn(a)
  const body = digest(a, mode === 'all'),
    lines = body.split('\n')
  const root = useRef(null)
  const change = (k) => {
    set(k)
    root.current.scrollTop = 0
  }
  return (
    <Dialog label="进度简报" close={close} cl="digest">
      <DialogTitle label="进度简报" close={close} />
      <div class="digest-choices">
        <Segments
          value={mode}
          onChange={change}
          label="简报内容"
          values={[
            ['all', '全部进度'],
            ['now', '待办与推进中'],
            ['diff', '上次以来' + (delta?.size ? ' ' + delta.size : '')],
          ]}
        />
      </div>
      <div class="dialog-body stack" ref={root}>
        {mode === 'diff' ? (
          <Delta a={a} delta={delta} />
        ) : (
          <>
            <Code key={mode} text={body}>
              {lines.map((line, i) => (
                <Fragment key={i}>
                  {i > 0 && '\n'}
                  {i === 0 || (i > 0 && !lines[i - 1] && line) ? (
                    <b>{line}</b>
                  ) : line.startsWith('  下一步') ? (
                    <span class="sub">{line}</span>
                  ) : (
                    line
                  )}
                </Fragment>
              ))}
            </Code>
            {!__REPLAY__ && <small>简报含真实工程和标题，仅在本机生成。复制后请留意分享范围。</small>}
          </>
        )}
      </div>
      <footer class="dialog-foot">
        <Button cl="ghost" icon="stack" onClick={() => a.go('issues')}>
          进入需求池
        </Button>
        <Button cl="primary" icon="inbox" onClick={() => a.go('inbox')}>
          查看待办
        </Button>
      </footer>
    </Dialog>
  )
}
function Data({ a, close }) {
  const [warn, set] = useState(''),
    [example, pick] = useState(a.scene)
  const { status, repos } = a.data,
    skipped = status.offline_skipped_repos,
    missing = status.incomplete_repos,
    uncovered = a.data.uncoveredRepos || []
  const { scenes, switchData: apply } = a
  const change = (id) => {
    if (a.drafts.length + Object.keys(a.edits).length + Object.keys(a.replies).length + a.notes.length)
      set(id)
    else apply(id)
  }
  const library = a.data.retro || a.data.library
  const designs = status.issues.filter((i) => i.design)
  const requests = status.issues.filter((i) => i.requestText).length
  const gaps = new Set([...skipped, ...missing, ...uncovered]).size
  const invalid = repos.filter((r) => !r.config?.ok).length
  return (
    <Dialog close={close} label="数据来源">
      <DialogTitle close={close} label="数据来源" />
      <div class="dialog-body stack">
        <div class="between wrap">
          <h2>{__REPLAY__ ? '示例数据' : '本机只读快照'}</h2>
        </div>
        {__REPLAY__ && warn && (
          <Note tone="amber">
            切换后将清空本窗口的所有草稿与便签。请先复制需要保留的内容。
            <div class="line mt8">
              <Button cl="danger sm" onClick={() => apply(warn)}>
                放弃并切换到{scenes.find(([k]) => k === warn)?.[1]}
              </Button>
              <Button cl="sm" onClick={() => set('')}>
                取消
              </Button>
            </div>
          </Note>
        )}
        {__REPLAY__ && (
          <div class="demo-switch stack g8">
            <div class="between wrap">
              <b class="f13">体验场景</b>
              <div class="line">
                <ButtonSelect
                  label="体验场景"
                  value={example}
                  onChange={(id) => {
                    pick(id)
                    set('')
                  }}
                  options={scenes}
                />
                <Button cl="outline" onClick={() => change(example)} disabled={example === a.scene}>
                  {example === a.scene ? '已选择' : '切换场景'}
                </Button>
              </div>
            </div>
            <small>{scenes.find(([id]) => id === example)?.[2]}</small>
          </div>
        )}
        <p class="f13">
          {__REPLAY__
            ? '工程名称用于展示，所有记录与配置为示例。'
            : '采集于 ' +
              new Date(a.data.capturedAt).toLocaleString('zh-CN') +
              '。仅含当前负责人的 Loop 需求，' +
              (status.filter.include_ended ? '包含已结束的记录。' : '未读取已结束的记录。') +
              '资料可能含有个人内容，请仅保留在本机。'}
        </p>
        {library && (
          <div class="line wrap g8">
            {!!designs.length && (
              <Pill>
                {__REPLAY__ ? '设计示例' : '设计已核对'} {designs.filter((i) => i.design.text).length} /{' '}
                {designs.length}
              </Pill>
            )}
            {!!requests && <Pill>需求原文 {requests} 份</Pill>}
            {library.notes && library.notes.file?.state !== '不可读' && <Pill>摩擦 {library.notes.rows.length} 条</Pill>}
            {library.reports && <Pill>报告 {library.reports.length} 份</Pill>}
          </div>
        )}
        <details class="data-coverage" open={!!(gaps || invalid)}>
          <summary>
            工程覆盖　{repos.length - gaps} / {repos.length} 查全　·　
            {invalid ? invalid + ' 个配置待查' : '配置校验通过'}
          </summary>
          <div class="rows mt8">
            {repos.map((r) => (
              <Row key={r.id} name={short(r.id)} sub={r.config?.ok ? '配置校验通过' : '配置需要核查'}>
                <Pill
                  tone={
                    skipped.includes(r.id) || missing.includes(r.id) || uncovered.includes(r.id)
                      ? 'amber'
                      : 'muted'
                  }
                >
                  {skipped.includes(r.id)
                    ? '允许离线 · 已跳过'
                    : missing.includes(r.id)
                    ? r.coverage === 'denied' ? '授权不足' : r.coverage === 'slug_collision' ? '同名跨站冲突' : '未查全'
                    : uncovered.includes(r.id)
                    ? '未覆盖 · 缺少账号'
                    : __REPLAY__
                    ? '模拟'
                    : '已读取'}
                </Pill>
              </Row>
            ))}
          </div>
        </details>
        {a.data.warnings.map((w, k) => (
          <Note key={k} tone="amber">
            {w}
          </Note>
        ))}
      </div>
    </Dialog>
  )
}
function Appearance({ a, close }) {
  return (
    <Dialog close={close} label="外观与快捷键">
      <DialogTitle close={close} label="外观与快捷键" />
      <div class="dialog-body stack">
        <div>
          <Row name="主题">
            <Segments
              label="主题"
              value={a.theme}
              values={[
                ['light', '浅色'],
                ['dark', '深色'],
                ['system', '跟随系统'],
              ]}
              onChange={(v) => a.pref('theme', v)}
            />
          </Row>
          <Row name="信息密度" sub="调整列表与控件高度">
            <Segments
              label="密度"
              value={a.density}
              values={[
                ['normal', '舒适'],
                ['compact', '紧凑'],
              ]}
              onChange={(v) => a.pref('density', v)}
            />
          </Row>
          {__REPLAY__ && <Row name="平台预览" sub="路径、字体顺序和快捷键">
            <Segments
              label="平台"
              value={a.os}
              values={[
                ['auto', '自动'],
                ['mac', 'macOS'],
                ['windows', 'Windows'],
              ]}
              onChange={(v) => a.pref('os', v)}
            />
          </Row>}
        </div>
        <h3>快捷键</h3>
        <div class="rows box">
          <Row name="检索需求和命令">
            <kbd>{a.hot}</kbd> 或 <kbd>/</kbd>
          </Row>
          <Row name="新建需求草稿">
            <kbd>N</kbd>
          </Row>
          <Row name="外观与快捷键">
            <kbd>?</kbd>
          </Row>
          <Row name="关闭最上层或返回来处">
            <kbd>Esc</kbd>
          </Row>
          <Row name="在需求列表中移动">
            <kbd>↑ ↓</kbd>
            <kbd>Home / End</kbd>
          </Row>
          <Row name="移动焦点">
            <kbd>Tab</kbd>
            <kbd>Shift + Tab</kbd>
          </Row>
        </div>
        <p class="small">偏好保存在当前浏览器。输入文字或使用输入法时，单键快捷键停用。</p>
      </div>
    </Dialog>
  )
}
function Onboard({ a, close }) {
  const [name, setName] = useState(''),
    [mode, setMode] = useState('github'),
    [path, folder] = useState(''),
    [group, nameGroup] = useState(''),
    [show, preview] = useState(false)
  const valid =
    /^[\w.-]+(?:\/[\w.-]+)+$/.test(name) &&
    !name.split('/').some((x) => x === '.' || x === '..') &&
    /^(?:[A-Za-z]:[\\/]|\/|~\/)/.test(path) &&
    !/[\x00-\x1f"$`%;&|<>!]/.test(path)
  const exists = a.data.repos.some((r) => r.id.toLowerCase() === name.toLowerCase())
  return (
    <Dialog close={close} label="接入工程">
      <DialogTitle close={close} label="接入工程" />
      <div class="dialog-body stack">
        <Note>先预览主检出、平台和工程组。这里只生成接入清单，实际登记以命令行探测及确认结果为准。</Note>
        <div class="field">
          <span>平台</span>
          <Segments
            value={mode}
            values={[
              ['github', 'GitHub'],
              ['gitlab', 'GitLab'],
            ]}
            onChange={setMode}
            label="平台"
          />
        </div>
        <label class="field">
          仓库标识
          <input
            data-first
            placeholder="team/project"
            value={name}
            onInput={(e) => setName(e.currentTarget.value.trim())}
          />
        </label>
        <label class="field">
          本地主检出路径
          <input
            placeholder={a.win ? 'D:\\Projects\\project' : '~/Projects/project'}
            value={path}
            onInput={(e) => folder(e.currentTarget.value)}
          />
        </label>
        <label class="field">
          工程组（可选）
          <input
            placeholder="填写已有组或新组的名称"
            value={group}
            onInput={(e) => nameGroup(e.currentTarget.value)}
          />
        </label>
        {exists ? (
          <Note tone="amber">仓库已登记，请前往工程管理检查配置。</Note>
        ) : show && !valid ? (
          <Note tone="red">需要完整的仓库标识和本地绝对路径。复杂路径请在终端进入主检出后直接预览。</Note>
        ) : (
          show && (
            <>
              <Code
                caption="接入清单"
                text={[
                  mode,
                  name,
                  path,
                  group || '未分组',
                  '核对登录账号、默认分支、必需检查和合并权限。',
                ].join('\n')}
              />
              <Code caption="进入目标主检出后执行 · 仅预览" text="loop init --dry-run --json" />
              <small>仅回答预览要求补齐的项。核对登记差异，确认后再用预览给出的参数完成接入。</small>
            </>
          )
        )}
      </div>
      <footer class="dialog-foot">
        <Button cl="ghost" onClick={close}>
          关闭
        </Button>
        {!exists && (
          <Button cl="primary" onClick={() => preview(true)}>
            {show && valid ? '更新预览' : '预览接入'}
          </Button>
        )}
      </footer>
    </Dialog>
  )
}
export function Overlay({ a, pop, close }) {
  const p = { a, close }
  switch (pop.type) {
    case 'note':
      return <NoteDraft {...p} />
    case 'new':
      return <NewIssue {...p} existing={pop.i} seed={pop.seed} />
    case 'appearance':
      return <Appearance {...p} />
    case 'scope':
    case 'search':
      return (
        <Search {...p} trigger={pop.trigger} scopeOnly={pop.type === 'scope'} initial={pop.query} resume={pop.resume} settingsOnly={pop.settingsOnly} />
      )
    case 'data':
      return <Data {...p} />
    case 'digest':
      return (
        <Digest
          {...p}
          a={
            pop.scope && pop.scope !== a.scope
              ? {
                  ...a,
                  scope: pop.scope,
                  view: scoped(a.data, pop.scope),
                  go: (k, options) => a.choose(pop.scope, k, options),
                }
              : a
          }
          initial={pop.mode}
        />
      )
    case 'onboard':
      return !__REPLAY__ && a.data.canPreview ? (
        <Dialog close={close} label="接入工程">
          <DialogTitle close={close} label="接入工程" />
          <div class="dialog-body stack">
            <Note>选择一个本地工程，检查登记、绑定与初始化缺项。预览可能查询远端账号和流水线。</Note>
            <InitPreview />
          </div>
        </Dialog>
      ) : <Onboard {...p} />
    case 'edit':
      return <ConfigEdit {...p} item={pop.item} repo={pop.repo} layer={pop.layer} tier={pop.tier} />
    case 'preview':
      return <Preview {...p} registration={pop.registration} />
    case 'tool':
      return (
        <Dialog label={pop.c.name} close={close}>
          <DialogTitle label={pop.c.name} close={close} />
          <div class="dialog-body">
            <ToolBody a={a} c={pop.c} />
          </div>
        </Dialog>
      )
  }
}

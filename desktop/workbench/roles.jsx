import { CopyText } from './reader.jsx'
import {
  h,
  Fragment,
  I,
  Button,
  IconButton,
  Segments,
  Pill,
  Empty,
  Note,
  useLayoutEffect,
  useEffect,
  usePageValue,
  useRef,
  moveRow,
} from './ui.jsx'
import { slots, includes } from '../prototype/model.js'
import {
  draftKey,
  stageOverrides,
  roleSource,
  roleKey,
  modelParts,
  effectiveModels,
  namesFor,
  rolesUsing,
  modelAfter,
} from './scope.js'
const duties = {
  stage: '给没有单独指定模型的承接、规划、交付、验证和上线阶段提供候选。',
  intake: '厘清目标、范围、风险和需要用户决策的取舍。',
  planning: '拆分阶段，确定验收标准、测试期望和参与工程。',
  delivery: '执行分阶段交付，提交可独立核验的结果。',
  verification: '在指定环境核对交付结果，保留真实验证证据。',
  release: '检查上线所需的前提、授权和回退安排。',
  fix: '处理已确认的问题，按修复范围重新验证。',
  ruling: '对争议或阻断项进行独立判断，给出处理意见。',
  follow: '在约定时段跟进外部反馈和已有承诺。',
  retro: '梳理交付、返工和摩擦，提炼可追踪的改进项。',
  scheduler: '根据依赖、资源与等待状态安排下一步。',
  patrol: '检查运行状态，识别需要唤醒、确认或处理的异常。',
  subagent: '在独立上下文中完成会话委派的子任务。',
}
const cohorts = [
  ['stage', 'intake', 'planning', 'delivery', 'verification', 'release'],
  ['fix', 'ruling', 'follow', 'retro', 'scheduler', 'patrol', 'subagent'],
]
const named = (k) => 'models.' + k
function Identity({ id }) {
  const { name, effort } = modelParts(id)
  return (
    <>
      <span class="identity-name">{name}</span>
      {effort && <span class="effort">{effort}</span>}
    </>
  )
}
function roleHits(f, model, query) {
  return includes(
    [
      f.label,
      f.key,
      f.group,
      roleSource(model),
      duties[roleKey(f)],
      ...effectiveModels(model).flatMap((c) => [c.model, c.use]),
    ].join(' '),
    query
  )
}
export function Roles({ a, p, items, edit }) {
  const models = p.config.models
  const defaultItem =
    items.find((f) => f.key === a.opts.highlight) ||
    items.find((f) => models[roleKey(f)]?.count > 1) ||
    items.find((f) => f.key === 'models.stage')
  const [chosen, select] = usePageValue(a, 'role', roleKey(defaultItem))
  const [group, setGroup] = usePageValue(a, 'role-group', 'role')
  const [q, search] = usePageValue(a, 'role-query', '')
  const [picked, setPick] = usePageValue(a, 'model-picked', '')
  const wall = useRef(null)
  const entries = items.filter((f) => roleHits(f, models[roleKey(f)], q))
  const keys = entries.map(roleKey),
    families = new Map()
  for (const id of keys) {
    const entry = models[id],
      candidates = effectiveModels(entry)
    for (const c of candidates.length
      ? candidates
      : [{ model: entry?.count ? '名称未采集' : roleSource(entry) }]) {
      const { name } = modelParts(c.model)
      if (!families.has(name)) families.set(name, new Set())
      families.get(name).add(id)
    }
  }
  const relevant =
    group === 'role'
      ? keys
      : Array.from(
          families.get(picked) ||
            Array.from(families.values()).find((t) => t.has(chosen)) ||
            families.values().next().value ||
            []
        )
  const id = relevant.includes(chosen) ? chosen : relevant[0],
    current = models[id],
    f = entries.find((item) => roleKey(item) === id)
  const activeName =
    group === 'model'
      ? families.get(picked)?.has(id)
        ? picked
        : Array.from(families).find(([, keys]) => keys.has(id))?.[0]
      : ''
  const metrics = Object.values(models)
  const specified = metrics.filter((m) => m.source === '个人').length
  const inherit = metrics.filter((m) => m.source === '沿用 stage').length
  const dirty = (k) => a.edits[draftKey(p, '个人', named(k))]
  const choose = (k) => {
    select(k)
    setPick('')
  }
  const direct = (k) => {
    choose(k)
    search('')
    setGroup('role')
  }
  useLayoutEffect(() => {
    if (a.returning) return
    const selected = wall.current?.querySelector('[aria-pressed="true"]')
    if (!selected) return
    const top = selected.offsetTop,
      bottom = top + selected.offsetHeight
    if (top < wall.current.scrollTop || bottom > wall.current.scrollTop + wall.current.clientHeight) {
      wall.current.scrollTop =
        top < wall.current.clientHeight - selected.offsetHeight
          ? 0
          : top - Math.floor(wall.current.clientHeight / selected.offsetHeight / 2) * selected.offsetHeight
    }
  }, [a.opts, group, id, q, activeName])
  const inspector = useRef(null)
  useEffect(() => {
    if (a.returning || !a.opts.highlight || !inspector.current) return
    const box = inspector.current
    const selected = wall.current?.querySelector('[aria-pressed="true"]')
    if (box.getBoundingClientRect().top > innerHeight - 265) {
      box.scrollIntoView({ block: 'start' })
      box.focus({ preventScroll: true })
    } else selected?.focus({ preventScroll: true })
  }, [a.opts])
  const links = (ks) => (
    <div class="role-links">
      {ks.map((k) => (
        <button key={k} onClick={() => direct(k)}>
          {slots[k]}
          <I n="right" size={13} />
        </button>
      ))}
    </div>
  )
  const next = id && modelAfter(p, id, a.edits)
  const following = stageOverrides(models)
  const family = id ? rolesUsing(models, id) : []
  const candidates = effectiveModels(current)
  return (
    <div class="stack g12 role-page">
      <div class="between wrap">
        <div class="wrap g12">
          <h2>角色分工</h2>
          <span class="sub f13">
            {specified} 个单独设置{inherit > 0 ? ` · ${inherit} 个沿用通用` : ''}
            {metrics.length - specified - inherit
              ? ` · ${metrics.length - specified - inherit} 个使用默认`
              : ''}
          </span>
        </div>
        <button
          class="link f13"
          onClick={() => a.go('settings', { tab: '文件与覆盖', expandFile: '个人', raw: true })}
        >
          <I n="file" size={15} />
          个人偏好原文
        </button>
      </div>
      <div class="role-desk">
        <div class="role-map box">
          <div class="map-head">
            <Segments
              label="模型分组"
              values={[
                ['role', '按角色'],
                ['model', '按模型'],
              ]}
              value={group}
              onChange={(g) => {
                setPick('')
                setGroup(g)
              }}
            />
            <label class="inputWithI">
              <I n="search" size={15} />
              <input
                type="search"
                aria-label="查找角色或模型"
                placeholder="角色、模型或用途"
                value={q}
                onInput={(e) => search(e.currentTarget.value)}
              />
            </label>
          </div>
          <div class="role-scroll" ref={wall} onKeyDown={(e) => moveRow(e, '.map-row', true)}>
            {!keys.length ? (
              <Empty icon="search" title="没有匹配的角色">
                <Button cl="ghost" onClick={() => search('')}>
                  清除筛选
                </Button>
              </Empty>
            ) : group === 'role' ? (
              cohorts.map((ks, n) => {
                const rows = ks.filter((k) => keys.includes(k))
                if (!rows.length) return null
                return (
                  <div key={n} class="map-band">
                    <div class="map-divider">
                      <span>{n ? '独立角色' : '通用与阶段'}</span>
                      <span>配置候选</span>
                      <span>来源</span>
                    </div>
                    {rows.map((k) => {
                      const m = models[k],
                        c = effectiveModels(m)[0],
                        label = c
                          ? c.model
                          : m?.count
                          ? '名称未采集'
                          : m?.source === '当前会话'
                          ? '随当前会话'
                          : '随使用工具'
                      return (
                        <button
                          key={k}
                          title={
                            [slots[k], namesFor(m) || label, roleSource(m)].join(' · ') + '\n' + duties[k]
                          }
                          class="map-row"
                          aria-pressed={id === k}
                          aria-label={slots[k] + '，' + (namesFor(m) || label) + '，' + roleSource(m)}
                          onClick={() => choose(k)}
                        >
                          <span class="role-key">
                            {slots[k]}
                            {dirty(k) && <i class="draft-dot" title="有草稿" />}
                          </span>
                          <span class={'model-compact ' + (c ? '' : 'sub')}>
                            <span class="model-name">{modelParts(label).name}</span>
                            {modelParts(label).effort && <small>{modelParts(label).effort}</small>}
                            {m?.count > 1 && <em>+{m.count - 1}</em>}
                          </span>
                          <span class={'map-origin ' + (m?.source === '个人' ? 'specific' : '')}>
                            {m?.source === '个人' ? '个人' : m?.source === '沿用 stage' ? '沿用通用' : '默认'}
                          </span>
                        </button>
                      )
                    })}
                  </div>
                )
              })
            ) : (
              Array.from(families).map(([name, roles]) => (
                <button
                  key={name}
                  class="map-row family"
                  aria-pressed={name === activeName}
                  onClick={() => {
                    setPick(name)
                    select(Array.from(roles)[0])
                  }}
                >
                  <span class="between">
                    <b>{name}</b>
                    <small>{roles.size} 个角色</small>
                  </span>
                  <span class="f13 sub">{[...roles].map((k) => slots[k]).join('、')}</span>
                </button>
              ))
            )}
          </div>
        </div>
        {id && f ? (
          <section
            class="box role-inspector"
            key={id}
            ref={inspector}
            tabIndex={-1}
            aria-label={'角色详情 · ' + slots[id]}
          >
            {group === 'model' && (
              <div class="stack g8 role-picker">
                <div class="wrap g8">
                  {relevant.map((k) => (
                    <button class="choice" aria-pressed={id === k} key={k} onClick={() => select(k)}>
                      {slots[k]}
                    </button>
                  ))}
                </div>
              </div>
            )}
            <div class="between wrap">
              <div class="line g8">
                <h2 title={duties[id]}>{slots[id]}</h2>
                <Pill tone={current?.source === '个人' ? 'blue' : 'muted'}>{roleSource(current)}</Pill>
              </div>
              <Button icon="edit" cl="primary" onClick={() => edit(a, p, f, '个人')}>
                {dirty(id) ? '继续调整' : current?.source === '个人' ? '调整模型' : '单独设置'}
              </Button>
            </div>
            {current?.methods && <small>仅用于{current.methods.map(k => slots[k]).join('、')}的本地方法包</small>}
            {candidates.length ? (
              <div class="sequence">
                <div class="between">
                  <h3 title="按用途匹配，再按候选顺序尝试">配置候选</h3>
                </div>
                <ol>
                  {candidates.map((c, k) => (
                    <li key={k}>
                      <span class="sequence-no">{k + 1}</span>
                      <div class="stack g4">
                        <b>
                          <Identity id={c.model} />
                        </b>
                        {c.use && <p>{c.use}</p>}
                      </div>
                    </li>
                  ))}
                </ol>
              </div>
            ) : current?.count ? (
              <Note>{current.count} 个候选，名称未采集。请重新读取。</Note>
            ) : (
              <div class="empty-route">
                <I n="cpu" size={21} />
                <span>
                  {id === 'subagent'
                    ? '跟随当前会话'
                    : cohorts[0].includes(id)
                    ? '未设置通用候选，沿用工具默认'
                    : '沿用工具默认，不跟随通用阶段'}
                </span>
              </div>
            )}
            {dirty(id) && (
              <Note tone="blue">
                预览中的候选　{namesFor(next) || roleSource(next)}　
                <button class="link" onClick={() => a.modal('preview')}>
                  核对调整
                </button>
              </Note>
            )}
            {id === 'stage' ? (
              <div class="role-rel">
                <small>{following.length ? '跟随通用阶段' : '没有角色跟随通用阶段'}</small>
                {links(following)}
              </div>
            ) : current?.source === '沿用 stage' ? (
              <div class="role-rel">
                <small>继承自</small>
                {links(['stage'])}
              </div>
            ) : family.length > 0 ? (
              <div class="role-rel">
                <small>共用候选的角色</small>
                {links(family)}
              </div>
            ) : null}
            <div class="detail-foot">
              <div class="between wrap">
                <CopyText showKey text={f.key} label={'复制字段名 ' + f.key} />
                <span>个人偏好 · 本机各工程</span>
              </div>
              {current?.count > 0 && (
                <button
                  class="link f13"
                  onClick={() =>
                    a.go('settings', {
                      tab: '文件与覆盖',
                      expandFile: '个人',
                      raw: true,
                      readTerm: current?.source === '沿用 stage' ? 'stage' : id,
                    })
                  }
                >
                  在原文中定位此项
                  <I n="right" size={13} />
                </button>
              )}
            </div>
          </section>
        ) : (
          <div class="box empty-route">
            <I n="filter" />
            <span>没有匹配的模型</span>
          </div>
        )}
      </div>
    </div>
  )
}

export function CandidateEditor({ value = [], change, models = {} }) {
  const reference = new Map()
  for (const [key, entry] of Object.entries(models)) {
    for (const c of effectiveModels(entry)) {
      if (!reference.has(c.model)) reference.set(c.model, [])
      reference.get(c.model).push(slots[key] || key)
    }
  }
  const focus = (n) =>
    requestAnimationFrame(() => document.querySelectorAll('.candidate-input input')[n]?.focus())
  const rows = value?.length ? value : [{ model: '', use: '' }]
  const revise = (index, k, v) => change(rows.map((item, n) => (index === n ? { ...item, [k]: v } : item)))
  function move(n, diff) {
    const ordered = [...rows],
      [entry] = ordered.splice(n, 1)
    ordered.splice(n + diff, 0, entry)
    change(ordered)
    focus(n + diff)
  }
  return (
    <div class="candidate-form">
      <div class="between wrap">
        <h3>候选顺序</h3>
        <Button
          cl="ghost sm"
          icon="plus"
          onClick={() => {
            change([...rows, { model: '', use: '' }])
            focus(rows.length)
          }}
        >
          添加候选
        </Button>
      </div>
      {rows.map((c, n) => (
        <div class="candidate-input" key={n}>
          <span class="sequence-no">{n + 1}</span>
          <div class="stack g8">
            <div class="line">
              <input
                class="grow"
                data-first={n === 0 ? true : undefined}
                value={c.model}
                placeholder="填写工具支持的模型标识"
                aria-label={'候选 ' + (n + 1) + ' 的模型标识'}
                onInput={(e) => revise(n, 'model', e.target.value)}
              />
              {!!reference.size && (
                <label class="reuse-model" title="从已配置的模型中选用，保留本条用途">
                  <span>选用已有</span>
                  <I n="down" size={13} />
                  <select
                    aria-label={'为候选 ' + (n + 1) + ' 选用已有模型'}
                    value=""
                    onChange={(e) => {
                      const next = e.currentTarget.value
                      if (next) revise(n, 'model', next)
                      e.currentTarget.value = ''
                      focus(n)
                    }}
                  >
                    <option value="">选用已有模型</option>
                    {Array.from(reference, ([id, roles]) => (
                      <option key={id} value={id} disabled={rows.some((row) => row.model.trim() === id)}>
                        {id} · {roles.slice(0, 2).join('、')}
                        {roles.length > 2 ? '等 ' + roles.length + ' 个角色' : ''}
                      </option>
                    ))}
                  </select>
                </label>
              )}
              {rows.length > 1 && (
                <div class="line">
                  <IconButton
                    icon="up"
                    disabled={!n}
                    label={'上移候选 ' + (n + 1)}
                    onClick={() => move(n, -1)}
                  />
                  <IconButton
                    icon="down"
                    disabled={n === rows.length - 1}
                    label={'下移候选 ' + (n + 1)}
                    onClick={() => move(n, 1)}
                  />
                  <IconButton
                    icon="trash"
                    label={'删除候选 ' + (n + 1)}
                    onClick={() => {
                      change(rows.filter((_, i) => i !== n))
                      focus(Math.min(n, rows.length - 2))
                    }}
                  />
                </div>
              )}
            </div>
            <textarea
              rows="2"
              aria-label={'候选 ' + (n + 1) + ' 的用途'}
              placeholder="适合什么任务（选填）"
              value={c.use || ''}
              onInput={(e) => revise(n, 'use', e.target.value)}
            />
          </div>
        </div>
      ))}
    </div>
  )
}

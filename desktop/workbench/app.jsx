import { useDocuments } from './documents.jsx'
import { expireReplies } from './issues.js'
import {
  h,
  Fragment,
  I,
  IconButton,
  Logo,
  ProjectMark,
  Button,
  Empty,
  useEffect,
  useLayoutEffect,
  useState,
  useRef,
} from './ui.jsx'
import {
  uniqueRepo,
  scoped,
} from '../prototype/model.js'
import { Inbox } from './inbox.jsx'
import { Overview, Projects, Pool } from './board.jsx'
import { Settings } from './settings.jsx'
import { Retro } from './review.jsx'
import { Run, Tools } from './ops.jsx'
import { Issue, Overlay } from './dialogs.jsx'
import { changesIn } from './brief.js'
import {
  nextFrame,
  priorFrame,
  sameSection,
  capturePosition,
  restorePosition,
  captureFocus,
  restoreFocus,
} from './navigation.js'
export const pages = {
  home: ['工作台', 'home', Overview],
  inbox: ['待我处理', 'inbox', Inbox],
  issues: ['需求池', 'stack', Pool],
  runtime: ['运行与巡检', 'run', Run],
  retro: ['复盘中心', 'chart', Retro],
  repos: ['工程管理', 'folder', Projects],
  settings: ['配置中心', 'tune', Settings],
  tools: ['工具与帮助', 'book', Tools],
}
const getPref = (k, v) => {
  try {
    return localStorage.getItem('ll-ux-' + k) || v
  } catch {
    return v
  }
}
const setPref = (k, v) => {
  try {
    localStorage.setItem('ll-ux-' + k, v)
  } catch {}
}
const windows = /win/i.test(navigator.userAgentData?.platform || navigator.platform)
const timeOf = (t) =>
  t
    ? new Intl.DateTimeFormat('zh-CN', {
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      }).format(new Date(t))
    : ''
export function Shell({ replay, liveData, refresh, busy, message: scanMessage }) {
  const { entry = 'home', optionsAtStart = {}, initialIssue, openingDialog } = replay || {}
  const [scene, setScene] = useState(replay?.initialScene)
  const demo = __REPLAY__
  const snapshot = demo ? replay.samples[scene] : liveData
  const [page, setPage] = useState(entry),
    [scope, setScope] = useState('*'),
    [opts, options] = useState(optionsAtStart),
    [compact, fold] = useState(false),
    [drawer, setDrawer] = useState(initialIssue),
    [pop, popup] = useState(openingDialog),
    [mobile, setMobile] = useState(false)
  const needFiles = pop?.type === 'search' || (page === 'settings' && ['文件与覆盖', '提示词'].includes(opts.tab))
  const { data, reader, loadRetro } = useDocuments(snapshot, needFiles, pop?.type === 'search' && !pop.settingsOnly)
  const [theme, paint] = useState(() => getPref('theme', 'light')),
    [density, resize] = useState(() => getPref('density', 'normal')),
    [os, setOS] = useState(() => demo ? getPref('os', 'auto') : 'auto')
  const [drafts, setDrafts] = useState([]),
    [plans, setPlans] = useState({}),
    [replies, setReplies] = useState({}),
    [edits, edit] = useState({}),
    [notes, setNotes] = useState([]),
    [message, toast] = useState('')
  const activeIssue = drawer && data.status.issues.find(i => i.issue === drawer.i.issue)
  useLayoutEffect(() => {
    if (demo) return
    setReplies(prev => expireReplies(prev, snapshot.status.issues))
  }, [snapshot])
  useLayoutEffect(() => {
    if (drawer && !activeIssue) setDrawer(null)
  }, [drawer, activeIssue])
  const timers = useRef(null),
    main = useRef(null),
    view = scoped(data, scope),
    win = os === 'windows' || (os === 'auto' && windows)
  const mod = win ? 'Ctrl' : '⌘',
    hot = mod + (win ? '+K' : ' K')
  const modal = (type, props = {}) => {
      setMobile(false)
      const origin = pop?.origin || captureFocus(main.current.querySelector('.canvas'))
      popup({ type, origin, trigger: pop?.trigger || (mobile ? main.current.querySelector('.expand-btn') : document.activeElement), ...props })
    },
    close = () => popup(null)
  function notify(s) {
    toast(s)
    clearTimeout(timers.current)
    timers.current = setTimeout(() => toast(''), 2800)
  }
  // Sidebar destinations start a fresh path. Links inside the content keep an
  // in-memory path back to the same workspace, filter and active detail tab.
  const [frame, setFrame] = useState({ serial: 0, trail: [], values: {} })
  const previous = frame.trail.at(-1),
    restore = useRef(null),
    returnFocus = useRef(null)
  // Only the change list drills into a second surface. It has its own scroll
  // position and keyboard focus, independent of the page behind the dialog.
  function captureDigest() {
    if (pop?.type !== 'digest') return null
    const body = document.querySelector('dialog.digest .dialog-body')
    return body ? { ...pop, mode: 'diff', resume: { y: body.scrollTop, focus: captureFocus(body) } } : null
  }
  function go(k, opt = {}, target = scope, deeper = false, values = {}) {
    const saved = deeper
      ? {
          page,
          scope,
          opts,
          position: capturePosition(main.current, pop?.origin),
          digest: captureDigest(),
          drawer: drawer
            ? {
                ...drawer,
                tab: frame.values.drawerTab || drawer.tab,
                focus: captureFocus(document.querySelector('.drawer')),
                offset: document.querySelector('.drawer .dialog-body')?.scrollTop || 0,
              }
            : null,
        }
      : null
    restore.current = null
    returnFocus.current = null
    setFrame(nextFrame(frame, saved, values))
    setDrawer(null)
    close()
    setPage(k)
    options(opt)
    setScope(target)
    setMobile(false)
    if (main.current) main.current.scrollTop = 0
  }
  function back() {
    const saved = priorFrame(frame)
    if (!saved) return
    restore.current = saved
    setFrame(saved.frame)
    setScope(saved.scope)
    setPage(saved.page)
    options(saved.opts)
    setDrawer(saved.drawer)
    setMobile(false)
    popup(saved.digest || null)
  }
  function choose(value, k = page, opt, deeper = false) {
    if (deeper && !opt && k === page && value === scope) {
      close()
      return
    }
    const retained = !opt && k === page ? sameSection(page, opts, frame.values) : {}
    go(k, opt ?? retained.opts, value, deeper, retained.values)
  }
  function open(i, tab, readTerm = '', search) {
    const within = view.repos.some((p) => p.id === i.repo)
    if (!within) go('home', {}, 'r:' + i.repo, true)
    setMobile(false)
    if (i.draft) return modal('new', { i })
    close()
    if (within && pop?.origin) returnFocus.current = pop.origin
    if (readTerm) delete frame.values['text:' + i.issue]
    setDrawer({
      i: { issue: i.issue, number: i.number },
      search: search && { ...pop, resume: search },
      crossScope: !within,
      tab,
      readTerm,
      digest: within ? captureDigest() : null,
      viaDigest: !within && pop?.type === 'digest',
      origin: within ? pop?.origin || captureFocus(main.current.querySelector('.canvas')) : null,
    })
  }
  function closeDrawer() {
    if (drawer?.viaDigest && previous?.digest) return back()
    setDrawer(null)
    if (drawer?.search) {
      if (drawer.crossScope && previous) back()
      returnFocus.current = drawer.search.origin
      popup(drawer.search)
    } else if (drawer?.digest) {
      returnFocus.current = null
      popup(drawer.digest)
    }
  }
  useLayoutEffect(() => {
    if (pop?.type !== 'digest' || !pop.resume) return
    const body = document.querySelector('dialog.digest .dialog-body')
    if (body) {
      body.scrollTop = pop.resume.y
      restoreFocus(body, pop.resume.focus)
    }
  }, [pop])
  useLayoutEffect(() => {
    if (!frame.serial || !main.current) return
    const saved = restore.current
    restore.current = null
    if (saved) {
      restorePosition(main.current, saved.position, !saved.drawer && !saved.digest)
      if (saved.drawer) {
        const body = document.querySelector('.drawer .dialog-body')
        if (body) {
          body.scrollTop = saved.drawer.offset
          restoreFocus(body.closest('.drawer'), saved.drawer.focus)
        }
        returnFocus.current = saved.drawer.origin
      }
    } else if (!drawer && !pop) main.current.querySelector('h1')?.focus({ preventScroll: true })
  }, [frame.serial])
  useLayoutEffect(() => {
    if (!drawer && !pop && returnFocus.current) {
      restoreFocus(main.current.querySelector('.canvas'), returnFocus.current)
      returnFocus.current = null
    }
  }, [drawer, pop])
  const drill = (k, opt) => {
    if (k === page && !opt) {
      close()
      setDrawer(null)
      return
    }
    const target =
      k === 'settings' && opt?.repo && !opt.compare && data.repos.some((p) => p.id === opt.repo)
        ? 'r:' + opt.repo
        : scope
    go(k, opt, target, true)
  }
  const config = (tab = '总览', repo) => drill('settings', { tab, repo })
  function switchData(scene) {
    setScene(scene)
    setDrafts([])
    edit({})
    setReplies({})
    setNotes([])
    choose('*', 'home', {})
  }
  function pref(k, v) {
    ;({ theme: paint, density: resize, os: setOS })[k](v)
    setPref(k, v)
  }
  const a = {
    data,
    view,
    reader,
    loadRetro,
    scene,
    opts,
    options,
    demo,
    stale: !!scanMessage,
    scenes: replay?.scenes,
    page,
    scope,
    win,
    hot,
    theme,
    density,
    os,
    pref,
    notify,
    open,
    modal,
    returning: !!restore.current,
    values: frame.values,
    go: drill,
    choose: (value, k, opt) => choose(value, k, opt, true),
    config,
    switchData,
    plans,
    setPlans,
    drafts,
    setDrafts,
    edits,
    edit,
    replies,
    setReplies,
    refreshConfig: () => refresh(true, data.status.filter.include_ended),
    busy,
    notes,
    setNotes,
    timeOf,
    close,
  }
  useLayoutEffect(() => {
    const match = matchMedia('(prefers-color-scheme: dark)')
    const sync = () => {
      document.documentElement.dataset.theme = theme === 'system' ? (match.matches ? 'dark' : 'light') : theme
    }
    sync()
    match.addEventListener('change', sync)
    return () => match.removeEventListener('change', sync)
  }, [theme])
  useLayoutEffect(() => {
    document.documentElement.dataset.density = density
    document.documentElement.dataset.os = win ? 'windows' : 'mac'
  }, [density, win])
  useEffect(() => {
    const change = () => {
      if (!matchMedia('(max-width:720px)').matches) setMobile(false)
    }
    window.addEventListener('resize', change)
    return () => window.removeEventListener('resize', change)
  }, [])
  useLayoutEffect(() => {
    const handle = (e) => {
      if (e.isComposing || e.keyCode === 229 || e.defaultPrevented) return
      const key = e.key.toLowerCase(),
        m = e.ctrlKey || e.metaKey
      if (pop || drawer || document.querySelector('dialog[open]')) return
      if (e.key === 'Escape') {
        if (mobile) switchNav()
        else if (previous && !e.repeat && !e.target.matches('textarea,input,select,[contenteditable]')) {
          e.preventDefault()
          back()
        }
        return
      }
      if (m && key === 'k') {
        e.preventDefault()
        setMobile(false)
        modal('search')
        return
      }
      if (e.target.matches('textarea,input,select,[contenteditable]')) return
      if (!m && !e.altKey && key === '/') {
        e.preventDefault()
        setMobile(false)
        modal('search')
      }
      if (!m && !e.altKey && key === 'n' && !e.repeat) {
        e.preventDefault()
        modal('new')
      }
      if (!m && !e.altKey && key === '?') {
        e.preventDefault()
        modal('appearance')
      }
    }
    window.addEventListener('keydown', handle)
    return () => window.removeEventListener('keydown', handle)
  })
  const dirty = !!(Object.keys(edits).length || Object.values(plans).some(Boolean) || drafts.length || notes.length || Object.keys(replies).length)
  useLayoutEffect(() => {
    const guard = (e) => {
      if (dirty) {
        e.preventDefault()
        e.returnValue = ''
      }
    }
    window.addEventListener('beforeunload', guard)
    return () => window.removeEventListener('beforeunload', guard)
  })
  const nav = (k) => (
    <button
      key={k}
      class={'navrow ' + (page === k ? 'selected' : '')}
      aria-current={page === k ? 'page' : undefined}
      aria-label={pages[k][0]}
      onClick={() => go(k)}
      title={pages[k][0]}
    >
      <I n={pages[k][1]} size={18} stroke={page === k ? 2 : 1.7} />
      <span class="navlabel">{pages[k][0]}</span>
      {k === 'inbox' && view.todo.length > 0 && <span class="badge">{view.todo.length}</span>}
      {k === 'settings' && Object.keys(edits).length > 0 && <span class="dirty" />}
    </button>
  )
  const [heading, , Page] = pages[page]
  const backTarget =
    previous &&
    (previous.digest
      ? '上次以来'
      : previous.drawer?.i
      ? '需求 #' +
        previous.drawer.i.number +
        ' · ' +
        ({ design: '正文', activity: '会话', deal: '待办', evidence: '验收与合并' }[previous.drawer.tab] ||
          '进展')
      : previous.page !== page
      ? pages[previous.page][0]
      : previous.scope !== scope
      ? previous.scope === '*'
        ? '全部工程'
        : previous.scope.startsWith('g:')
        ? previous.scope.slice(2)
        : uniqueRepo(data, previous.scope.slice(2))
      : previous.page === 'settings'
      ? { diff: '工程差异', prefs: '已设偏好' }[previous.values.mode] ||
        { 文件与覆盖: '偏好与原文', 提示词: '提示词 Hints' }[previous.opts.tab] ||
        previous.opts.tab ||
        '配置总览'
      : pages[previous.page][0])
  const delta = page === 'home' ? changesIn(a) : null
  const absent = new Set([...view.offline, ...view.missing, ...view.uncovered]).size
  const unreachable = absent > 0 && absent === view.repos.length && !view.issues.length
  const severe = !!(view.missing.length + view.uncovered.length)
  const incomplete = !!absent && !['tools', 'settings'].includes(page)
  const coverageDetails = [
    [view.offline, '离线跳过'],
    [view.missing, '未查全'],
    [view.uncovered, '未配置账号'],
  ].filter(([ids]) => ids.length)
  const focusToggle = useRef(null)
  useLayoutEffect(() => {
    if (!focusToggle.current) return
    main.current.closest('.layout').querySelector(focusToggle.current).focus({ preventScroll: true })
    focusToggle.current = null
  }, [mobile, compact])
  const switchNav = () => {
    const narrow = matchMedia('(max-width:720px)').matches
    const opening = narrow ? !mobile : compact
    focusToggle.current = opening ? '.collapse-btn' : '.expand-btn'
    if (narrow) setMobile(opening)
    else fold(!opening)
  }
  const pathTitle =
    scope === '*'
      ? '全部工程'
      : scope.startsWith('g:')
      ? '工程组 · ' + scope.slice(2)
      : uniqueRepo(data, scope.slice(2))
  return (
    <div class={'layout ' + (compact ? 'fold ' : '') + (mobile ? 'mobile-nav' : '')}>
      {mobile && <button class="underlay" aria-label="收起菜单" onClick={switchNav} />}
      <aside class="side" aria-label="主导航">
        <div class="brand">
          <button
            class="brand-title"
            title="返回全部工程"
            aria-label="Lite Loop 首页"
            onClick={() => choose('*', 'home')}
          >
            <Logo size={32} />
            <span>Lite Loop</span>
          </button>
          <IconButton icon="panel" label="收起导航" onClick={switchNav} size={18} cl="collapse-btn" />
        </div>
        <button
          class="finder"
          title={'搜索 ' + hot}
          aria-label="全局搜索"
          onClick={() => {
            setMobile(false)
            modal('search')
          }}
        >
          <I n="search" size={17} />
          <span>搜索</span>
          <kbd>{hot}</kbd>
        </button>
        <div class="nav-scroll">
          <nav class="nav">{['home', 'inbox', 'issues', 'runtime', 'retro', 'settings'].map(nav)}</nav>
          <div class="side-divider" />
          <div class="fold-repos">{nav('repos')}</div>
          <div class="side-heading">
            <button
              onClick={() => go('repos')}
              class={page === 'repos' ? 'sel' : ''}
              title="工程管理"
              aria-label="工程管理"
            >
              工程管理 <I n="right" size={14} />
            </button>
            <IconButton icon="plus" size={15} label="接入工程" onClick={() => modal('onboard')} />
          </div>
          <nav class="nav projects-nav">
            {data.repos.map((p) => {
              const applied = scope === 'r:' + p.id
              const count = data.status.issues.filter(
                (i) => i.repo === p.id && i.lifecycle !== '已结束'
              ).length
              const gap =
                data.status.offline_skipped_repos.includes(p.id) ||
                data.status.incomplete_repos.includes(p.id) ||
                data.uncoveredRepos?.includes(p.id)
              return (
                <button
                  class={'navrow ' + (applied ? 'chosen' : '')}
                  aria-pressed={applied}
                  key={p.id}
                  title={p.id + ' · ' + (gap ? '未覆盖' : count + ' 项未结束')}
                  aria-label={p.id}
                  onClick={() => choose(applied ? '*' : 'r:' + p.id, page === 'repos' ? 'home' : page)}
                >
                  <ProjectMark id={p.id} size={22} />
                  <span class="navlabel clip">{uniqueRepo(data, p.id)}</span>
                  {gap ? (
                    <I n="cloud" size={15} cl="end sub" />
                  ) : (
                    <small class="repo-count navlabel end" title={count + ' 项未结束'}>
                      {count || ''}
                    </small>
                  )}
                </button>
              )
            })}
          </nav>
        </div>
        <div class="side-bottom">
          <nav class="nav">{nav('tools')}</nav>
          <div class="side-bottom-line">
            <button onClick={() => modal('data')} title="数据来源">
              <span class="tinyDot" />
              Loop {data.version ? 'v' + data.version : '版本未知'}
            </button>
            <IconButton
              icon={theme === 'system' ? 'monitor' : theme === 'dark' ? 'moon' : 'sun'}
              label="外观与快捷键"
              size={17}
              onClick={() => modal('appearance')}
            />
          </div>
        </div>
      </aside>
      <main ref={main} class="main" inert={mobile || undefined} aria-label={heading}>
        <header class="toolbar">
          <div class="top-inner">
            <IconButton icon="panel" label="展开导航" aria-expanded={mobile} onClick={switchNav} cl="expand-btn" />
            {previous && (
              <IconButton
                icon="back"
                label={'返回' + backTarget}
                title={'返回' + backTarget + ' · Esc'}
                onClick={back}
                cl="context-back"
                size={19}
              />
            )}
            <h1 tabIndex={-1}>{heading}</h1>
            <button
              class="scope-trigger"
              onClick={() => modal('scope')}
              title={page === 'settings' ? '只切换查看范围，调整对象在编辑时选择' : '切换工程或工程组'}
              aria-label={'切换范围，当前为' + pathTitle}
            >
              <span class="clip">
                {page === 'settings' ? '查看 · ' : ''}
                {pathTitle}
              </span>
              <I n="down" size={14} />
            </button>
            <div class="grow" />
            {delta && (delta.size > 0 || delta.unseen.length > 0) && (
              <button
                class="brief-open change-open"
                aria-label="查看上次以来的变化"
                onClick={() => modal('digest', { mode: 'diff' })}
                title="查看上次以来的需求与配置变化"
              >
                <I n="clock" size={15} />
                <span>{delta.size > 0 ? delta.size + ' 项变化' : '未见记录待核实'}</span>
              </button>
            )}
            {page === 'home' && (
              <button
                class="brief-open"
                aria-label="进度简报"
                onClick={() => modal('digest')}
                title="查看与复制当前范围的进度简报"
              >
                <I n="note" size={15} />
                <span>进度简报</span>
              </button>
            )}
            {__REPLAY__ ? (
              <button class="snapshot" aria-label="示例数据" onClick={() => modal('data')} title="查看数据来源和覆盖范围">
                <I n="data" size={15} />
                <span>{scene === 'daily' ? '示例数据' : '示例 · ' + replay.scenes.find(([k]) => scene === k)[1]}</span>
                <I n="down" size={13} />
              </button>
            ) : (
              <button class="snapshot" aria-label="刷新本机状态" title="刷新本机状态"
                onClick={() => refresh(dirty, data.status.filter.include_ended)}>
                <I n="repeat" size={15} />
                <span>{busy ? '正在读取…' : '本机 Loop ' + data.version}</span>
                <time>{timeOf(data.capturedAt)}</time>
              </button>
            )}
            {page === 'settings' ? (
              <Button
                cl="outline config-search"
                icon="search"
                aria-label="查找配置"
                onClick={() => modal('search', { settingsOnly: true })}
              >
                <span>查找配置</span>
              </Button>
            ) : page === 'repos' ? (
              <Button
                cl="primary new-issue"
                icon="plus"
                aria-label="接入新工程"
                onClick={() => modal('onboard')}
              >
                <span>接入工程</span>
              </Button>
            ) : page === 'retro' ? (
              <Button cl="primary new-issue" icon="plus" aria-label="记录摩擦" onClick={() => modal('note')}>
                <span>记录摩擦</span>
              </Button>
            ) : (
              <Button cl="primary new-issue" icon="plus" aria-label="新建需求" onClick={() => modal('new')}>
                <span>新建需求</span>
              </Button>
            )}
          </div>
        </header>
        <div class="canvas" key={frame.serial}>
          {!__REPLAY__ && (
            <div class="coverage-line mb" role="status">
              <I n="info" size={15} />
              {!data.directory ? (scanMessage ? '' : '未能核对本机能力，工具仅供查阅。') :
                data.directory.missing.length ? '部分工具或字段未核实。' : ''}
              {!data.identity && '旧版仅列出状态涉及的仓库。'}
              {!data.canApply && '当前连接不支持保存，仍可查阅。'}
              {data.recovery && <button class="link" onClick={() => config()}>上次保存待核实</button>}
              {scanMessage || (data.status.filter.include_ended ? '含已结束需求' : '仅含未结束需求')}
              <button class="link" onClick={() => refresh(dirty, !data.status.filter.include_ended)}>
                {data.status.filter.include_ended ? '仅看未结束' : '读取历史'}
              </button>
              <button class="link" onClick={() => modal('data')}>查看读取范围</button>
            </div>
          )}
          {incomplete && (
            <button
              class={'coverage-line mb' + (severe ? ' warning' : '')}
              onClick={() => modal('data')}
              aria-label="查看数据来源和覆盖范围"
            >
              <I n="cloud" size={16} />
              <b>
                工程已查全 {view.repos.length - absent}/{view.repos.length}
              </b>
              {coverageDetails.map(([ids, label]) => (
                <span key={label}>
                  {absent === 1 ? uniqueRepo(a.data, ids[0]) + ' ' + label : label + ' ' + ids.length}
                </span>
              ))}
              <span class="coverage-jump">
                查看范围
                <I n="right" size={15} />
              </span>
            </button>
          )}
          {unreachable && ['inbox', 'runtime'].includes(page) ? (
            <Empty icon="cloud" title="当前范围没有可核实的数据">
              <Button onClick={() => modal('data')}>查看数据来源</Button>
            </Empty>
          ) : (
            <Page a={a} />
          )}
        </div>
      </main>
      {activeIssue && (
        <Issue key={drawer.i.issue + '|' + (drawer.readTerm || '')} a={a} {...drawer} i={activeIssue} close={closeDrawer} />
      )}
      {pop && <Overlay key={pop.type} pop={pop} a={a} close={close} />}
      {message && (
        <div class="toast" role="status">
          <I n="ok" size={16} />
          {message}
        </div>
      )}
    </div>
  )
}

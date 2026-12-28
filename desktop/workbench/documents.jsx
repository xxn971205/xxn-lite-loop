import { h, useEffect, useState, useRef } from './ui.jsx'
import { readingSession, withDocuments } from './issues.js'

export function useDocuments(snapshot, needFiles, search) {
  const current = useRef()
  const [, redraw] = useState(0)
  if (current.current?.snapshot !== snapshot) {
    const reader = snapshot.readerId && readingSession(window.loop, snapshot.readerId, () => redraw(n => n + 1))
    current.current = { snapshot, reader }
  }
  const session = current.current
  useEffect(() => {
    if (!needFiles || !snapshot.configId || session.requested) return
    session.requested = true
    window.loop.config(snapshot.configId).catch(() => null).then(files => {
      if (current.current !== session) return
      session.data = files ? {
        ...snapshot, library: files.library,
        repos: snapshot.repos.map((p, index) => ({ ...p, library: files.repos[index] })),
      } : { ...snapshot, configError: '原文读取失败或配置已变化，请刷新后重试。' }
      redraw(n => n + 1)
    })
  }, [session, needFiles])
  function loadRetro() {
    if (!snapshot.retroId || session.retroRequested) return
    session.retroRequested = true
    window.loop.retro(snapshot.retroId).catch(() => null).then(files => {
      if (current.current !== session) return
      session.retro = files || { error: '复盘资料读取失败或身份已变化，请刷新后重试。' }
      redraw(n => n + 1)
    })
  }
  useEffect(() => {
    if (search) loadRetro()
  }, [session, search])
  const base = session.data || snapshot
  const data = session.retro ? { ...base, retro: session.retro } : base
  return { data: withDocuments(data, session.reader), reader: session.reader, loadRetro }
}

export function useDocument(a, i) {
  const { reader } = a
  const repo = a.data.repos.find(p => p.id === i.repo)
  const available = reader && repo?.coverage === 'complete'
  useEffect(() => {
    if (available) return reader.read(i.issue).cancel
  }, [reader, available, i.issue])
  if (a.demo) return ''
  if (!reader) return '当前引擎不支持读取需求正文'
  if (repo?.coverage === 'denied') return '无权读取'
  if (!available) return '工程未查全，请刷新后重试'
  return ({
    ready: '', denied: '无权读取', changed: '来源或版本已变化，请刷新',
    missing: '未找到需求', unavailable: '未能读取，请刷新后重试',
  })[i.detail?.state] ?? '正在读取…'
}

export function searchable(term) {
  return term.trim().length >= 2 && !/(^|\s)\S*#\d+(\s|$)/.test(term) && !/^\d+$/.test(term.trim())
}

export function BodySearch({ reader, view, term }) {
  const [paused, pause] = useState(false)
  const accessible = new Set(view.repos.filter(p => p.coverage === 'complete').map(p => p.id))
  const ids = view.issues.filter(i => accessible.has(i.repo)).map(i => i.issue)
  const scope = JSON.stringify(ids)
  useEffect(() => {
    if (paused || !reader) return
    let stopped = false, job
    const timer = setTimeout(async () => {
      for (const id of ids) {
        if (stopped) break
        job = reader.read(id)
        await job.done
      }
    }, 300)
    return () => {
      stopped = true
      clearTimeout(timer)
      job?.cancel()
    }
  }, [reader, scope, term, paused])
  const denied = view.repos.filter(p => p.coverage === 'denied').map(p => p.id)
  const skipped = view.repos.filter(p => !accessible.has(p.id) && p.coverage !== 'denied').map(p => p.id)
  let checked = 0
  for (const i of view.issues) {
    if (i.detail?.state === 'denied') denied.push(i.issue)
    else if (i.requestText || i.design?.text) checked++
    else if (i.detail) skipped.push(i.issue)
  }
  const pending = reader && ids.some(id => !reader.documents.has(id))
  return (
    <div class="body-search wrap g8 f13" role="status">
      <span>正文已检索 {checked}/{view.issues.length} · 未检索 {view.issues.length - checked}</span>
      {pending && <button class="link" onClick={() => pause(!paused)}>{paused ? '继续检索' : '取消检索'}</button>}
      {!reader && <span>当前引擎不支持正文检索</span>}
      {!!denied.length && <span>无权读取 · {denied.join('、')}</span>}
      {!!skipped.length && <span>未查全 · {skipped.join('、')}</span>}
    </div>
  )
}

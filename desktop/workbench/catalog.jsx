import {
  h,
  Fragment,
  I,
  ProjectMark,
  Button,
  IconButton,
  ButtonSelect,
  Empty,
  useRef,
  useLayoutEffect,
  usePageValue,
  moveRow,
} from './ui.jsx'
import { uniqueRepo, titleFor, bucket, buckets, tag } from '../prototype/model.js'
import { searchBody, issueBody, readingStart } from './catalog.js'
import { Reader, DesignText } from './reader.jsx'
import { designStatus } from './reading.js'
import { reportsFor, notesIn } from './retrospective.js'

export function DesignShelf({ a, rows, q }) {
  const [selected, pick] = usePageValue(a, 'shelf-id', a.opts.target || '')
  const list = useRef(null)
  const i = readingStart(rows, selected)
  const index = rows.indexOf(i)
  useLayoutEffect(() => {
    const menu = list.current,
      el = menu.querySelector('[aria-pressed="true"]')
    if (!el) return
    const rect = menu.getBoundingClientRect(),
      bounds = el.getBoundingClientRect()
    if (bounds.top < rect.top) menu.scrollTop += bounds.top - rect.top - 6
    if (bounds.bottom > rect.bottom) menu.scrollTop += bounds.bottom - rect.bottom + 6
  }, [i, rows.length])
  const term = searchBody(i, q) ? q.trim() : ''
  const move = (n) => pick(rows[index + n].issue)
  return (
    <div class="shelf">
      <div class="shelf-list box">
        <div class="between">
          <b>需求目录</b>
          <span>
            {rows.filter((i) => issueBody(i)).length} / {rows.length} 有正文
          </span>
        </div>
        <div role="group" aria-label="需求目录" ref={list} onKeyDown={(e) => moveRow(e, 'button', true)}>
          {rows.map((row) => (
            <button
              key={row.issue}
              aria-pressed={i === row}
              onClick={() => pick(row.issue)}
              title={row.title}
            >
              <span class="line g8">
                <ProjectMark size={18} id={row.repo} />
                <small class="clip">{titleFor(row)}</small>
              </span>
              <b>{row.title}</b>
              <span class="between g8">
                <small>
                  {bucket(row) === 'ended' ? row.closed?.result || '已结束' : buckets[bucket(row)]}
                </small>
                <small>
                  {row.design?.text
                    ? row.design.version != null
                      ? '设计 v' + row.design.version
                      : '设计正文'
                    : row.requestText
                    ? '需求原文'
                    : row.draft
                    ? issueBody(row)
                      ? '有正文'
                      : '仅标题'
                    : '未读入'}
                </small>
              </span>
            </button>
          ))}
        </div>
      </div>
      <div class="shelf-page">
        <div class="shelf-title between">
          <div class="stack g4 grow">
            <div class="line g8">
              <span class="clip">{titleFor(i)}</span>
              {!i.draft && (
                <>
                  <span>·</span>
                  <span>{tag(i)[0]}</span>
                </>
              )}
            </div>
            <h2 title={i.title}>{i.title}</h2>
          </div>
          <div class="flex g8 browse-buttons">
            <IconButton icon="left" label="上一篇需求" disabled={index === 0} onClick={() => move(-1)} />
            <span class="sub small">
              {index + 1} / {rows.length}
            </span>
            <IconButton
              icon="right"
              label="下一篇需求"
              disabled={index === rows.length - 1}
              onClick={() => move(1)}
            />
            <Button cl="outline sm" icon="upRight" onClick={() => a.open(i)}>
              {i.draft ? '编辑' : '进展详情'}
            </Button>
          </div>
        </div>
        <div class="shelf-compact">
          <ButtonSelect
            label="切换阅读需求"
            value={i.issue}
            options={rows.map((row) => [row.issue, titleFor(row) + ' · ' + row.title])}
            onChange={pick}
          />
        </div>
        {i.draft ? (
          issueBody(i) ? (
            <Reader
              key={i.issue + term}
              label="需求草稿"
              context={i.title}
              text={issueBody(i)}
              memory={a.values}
              stateKey={'draft:' + i.issue}
              initial={term}
            />
          ) : (
            <Empty icon="file" title="尚未填写目标或验收条件" />
          )
        ) : (
          <DesignText a={a} i={i} readTerm={term} shelf key={i.issue + term} />
        )}
      </div>
    </div>
  )
}
export function IssueCrosslinks({ a, i, change, deal = false }) {
  const notes = notesIn(a).all.filter((item) =>
    item.refs?.some((ref) => ref.toLowerCase() === i.issue.toLowerCase())
  )
  const links = reportsFor(a.data, i)
  const ended = bucket(i) === 'ended'
  const ready = !!issueBody(i) || !!a.reader
  if (!ended && !(deal && ready) && !links.length && !notes.length) return null
  return (
    <div class="issue-cross">
      {deal && ready && (
        <button onClick={() => change('design')}>
          <I n="book" size={15} />
          {i.design ? '核对需求设计 v' + i.design.version : '阅读需求原文'}
          <I n="right" size={14} />
        </button>
      )}
      {ended && (
        <button onClick={() => a.go('retro', { tab: '交付记录', target: i.issue })}>
          <I n="review" size={15} />
          交付与复盘结果
          <I n="right" size={14} />
        </button>
      )}
      {!!notes.length && (
        <button onClick={() => a.go('retro', { tab: '摩擦记录', search: i.issue, note: notes[0].id })}>
          <I n="chat" size={15} />
          关联摩擦 {notes.length}
          <I n="right" size={14} />
        </button>
      )}
      {links.map((r) => (
        <button key={r.plan} onClick={() => a.go('retro', { tab: '复盘报告', plan: r.plan })}>
          <I n="chart" size={15} />
          <span class="clip">{r.title}</span>
          <I n="right" size={14} />
        </button>
      ))}
    </div>
  )
}

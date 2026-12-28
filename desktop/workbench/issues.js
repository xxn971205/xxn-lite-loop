import { mainConflict } from '../prototype/model.js'

const targets = rows => Object.entries(rows || {}).sort().map(([repo, t]) => [repo, t.base_branch, t.head])

export function replyKey(i, q) {
  return JSON.stringify([i.issue, q.key, q.comment_id, q.topic, q.summary, q.options, q.recommendation,
    q.repo, q.pr, q.head, targets(q.targets), q.topic === '合并主分支' && targets(i.targets)])
}

export function suspended(i, q) {
  return q.drifted || (q.topic === '合并主分支' && (i.conflict_repo || mainConflict(i)))
}

export function activeReply(i, key) {
  return !!i?.unanswered_asks?.some(q => !suspended(i, q) && replyKey(i, q) === key)
}

export function expireReplies(drafts, issues) {
  const byId = new Map(issues.map(i => [i.issue, i]))
  const next = { ...drafts }
  for (const [key, draft] of Object.entries(drafts)) {
    if (!activeReply(byId.get(draft.issue), key)) next[key] = { ...draft, expired: true }
  }
  return next
}

export function readingSession(bridge, id, publish) {
  const pending = new Map()
  const documents = new Map()
  function read(ref) {
    if (documents.has(ref)) return { done: Promise.resolve(), cancel() {} }
    let job = pending.get(ref)
    if (!job) {
      job = { readers: 0 }
      pending.set(ref, job)
      job.done = bridge.issue(id, ref).catch(() => null).then(reply => {
        if (pending.get(ref) !== job) return
        pending.delete(ref)
        const result = reply || { state: 'unavailable' }
        documents.set(ref, result)
        publish(ref, result)
      })
    }
    job.readers++
    return {
      done: job.done,
      cancel() {
        if (pending.get(ref) !== job || --job.readers) return
        pending.delete(ref)
        bridge.cancelIssue(id, ref)
      },
    }
  }
  return { read, documents }
}

export function withDocuments(data, reader) {
  if (!reader?.documents.size) return data
  const issues = data.status.issues.map(i => {
    const detail = reader.documents.get(i.issue)
    if (!detail) return i
    if (detail.state !== 'ready') return { ...i, detail }
    return { ...i, detail, design: detail.design, requestText: detail.request_text }
  })
  return { ...data, status: { ...data.status, issues } }
}

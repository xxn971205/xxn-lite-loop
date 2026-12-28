import { h, Fragment, I, ProjectMark, Pill, moveRow } from './ui.jsx'
import { buckets, portfolio, uniqueRepo } from '../prototype/model.js'

const distribution = ['active', 'planned', 'queue', 'paused', 'external']
const nameOf = (k) => (k === 'todo' ? '待我处理' : k === 'external' ? '待对账' : buckets[k])
const dot = (k) => <i class="mix-dot" aria-hidden="true" style={{ background: 'var(--slice-' + k + ')' }} />

export function Portfolio({ a }) {
  const rows = portfolio(a.view)
  const max = Math.max(1, ...rows.map((r) => r.total ?? 0))
  const categories = distribution.filter((k) => k !== 'external' || rows.some((r) => r.counts.external))
  const columns = [...categories, 'todo']
  return (
    <div class="portfolio">
      <table
        class={categories.length === 5 ? 'has-external' : ''}
        aria-label="按主仓统计未结束需求"
        onKeyDown={(e) => moveRow(e, '.repo-identity')}
      >
        <thead>
          <tr>
            <th scope="col">主仓</th>
            <th scope="col" class="mix-head">
              未结束
            </th>
            {columns.map((k) => (
              <th key={k} scope="col">
                <span>
                  {k !== 'todo' && dot(k)}
                  {k === 'todo' ? '其中待办' : nameOf(k)}
                </span>
              </th>
            ))}
            <th scope="col">设置</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(({ repo: p, counts, total, todo, ended, gap }) => {
            const name = uniqueRepo(a.data, p.id),
              scope = 'r:' + p.id
            const forge = p.forge === 'github' ? 'GitHub' : p.forge === 'gitlab' ? 'GitLab' : '自动选择'
            const history = total === 0 && ended > 0
            const unavailable = total === null
            const values = columns.map((k) => [k, k === 'todo' ? todo : counts[k]])
            const open = (k) =>
              a.choose(scope, k === 'todo' ? 'inbox' : 'issues', { filter: k === 'todo' ? '全部' : k })
            const what = (gap ? '已查到 ' : '未结束 ') + total
            return (
              <tr key={p.id} class={unavailable ? 'not-read' : ''}>
                <th scope="row">
                  <button
                    class="repo-identity"
                    title={p.id}
                    aria-label={'打开 ' + name + ' 工作台'}
                    onClick={() => a.choose(scope, 'home')}
                  >
                    <ProjectMark id={p.id} size={31} />
                    <span class="grow">
                      <b class="clip">{name}</b>
                      <small class="clip">
                        {forge} · {p.groups.join('、') || '未分组'}
                        {gap && !unavailable ? ' · ' + gap : ''}
                      </small>
                    </span>
                  </button>
                </th>
                <td class="mix-cell">
                  {unavailable ? (
                    <button
                      class="mix-gap"
                      aria-label={name + ' ' + gap + '，查看范围'}
                      onClick={() => a.modal('data')}
                    >
                      <Pill
                        icon={gap === '离线跳过' ? 'cloud' : 'info'}
                        tone={gap === '离线跳过' ? 'muted' : 'amber'}
                      >
                        {gap === '未覆盖' ? '缺账号' : gap}
                      </Pill>
                    </button>
                  ) : total === 0 ? (
                    <div class="mix-sum history-row">
                      <b>{gap ? '—' : 0}</b>
                      {history && (
                        <button
                          class="mix-history"
                          aria-label={name + ' 已结束 ' + ended}
                          onClick={() => a.choose(scope, 'retro', { tab: '交付记录' })}
                        >
                          已结束 {ended}
                          <I n="right" size={13} />
                        </button>
                      )}
                    </div>
                  ) : (
                    <button
                      class="mix-sum"
                      title={name + ' · ' + what}
                      aria-label={name + ' ' + what}
                      onClick={() => open('all')}
                    >
                      <b>
                        {gap ? '≥' : ''}
                        {total}
                      </b>
                      <span class="mini-state" aria-hidden="true">
                        <span style={{ width: (100 * total) / max + '%' }}>
                          {categories
                            .filter((k) => counts[k])
                            .map((k) => (
                              <i key={k} style={{ flex: counts[k], background: 'var(--slice-' + k + ')' }} />
                            ))}
                        </span>
                      </span>
                    </button>
                  )}
                </td>
                {values.map(([k, n]) => {
                  const text = unavailable || (gap && !n) ? '—' : gap ? '≥' + n : n
                  return (
                    <td
                      key={k}
                      class={'stat-cell ' + (n > 0 ? 'nonzero ' : '') + (k === 'todo' ? 'is-todo' : '')}
                    >
                      {n > 0 ? (
                        <button
                          class="stat-hit"
                          aria-label={name + ' ' + nameOf(k) + ' ' + n}
                          title={name + ' · ' + nameOf(k) + ' ' + n}
                          onClick={() => open(k)}
                        >
                          <span class="stat-label">{nameOf(k)}</span>
                          <span class="stat-value">{text}</span>
                        </button>
                      ) : (
                        <span class="stat-zero">
                          <span class="stat-label">{nameOf(k)}</span>
                          {text}
                        </span>
                      )}
                    </td>
                  )
                })}
                <td class="mix-tune">
                  <button
                    aria-label={'查看 ' + name + ' 配置'}
                    title={'配置 · ' + name}
                    onClick={() => a.config('工程与轨道', p.id)}
                  >
                    <I n="tune" size={16} />
                    <span>配置</span>
                  </button>
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

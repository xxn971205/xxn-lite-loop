export function followView(i, stale) {
  const counts = i.history?.follow
  const row = i.follow
  const state = stale ? '上次快照 · 接手未核实' : row?.state || '接手未核实'
  return {
    group: counts?.group || i.plan?.follow_group || '群未记录',
    requested: { native: '原生', external: '外部托管' }[row?.requested_mode] || '未记录',
    state,
    reason: stale ? '刷新失败，请重试' : row?.reason,
    attempt: row?.attempt ? '第 ' + row.attempt + ' 次' : '',
    summaries: counts?.summaries_count ?? '未提供',
    commitments: counts?.commitments_count ?? '未提供',
  }
}

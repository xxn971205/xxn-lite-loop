function fileState(doc) {
  return ['有内容', '空文件'].includes(doc.state) ? '已加载' : doc.state
}

function preferences(layer, personal) {
  const overrides = {}
  if (layer !== personal) {
    for (const key of Object.keys(layer.declarations)) {
      if (Object.hasOwn(personal.declarations, key) && !layer.same_value.includes(key))
        overrides[key] = { personal: personal.declarations[key], repo: layer.declarations[key] }
    }
  }
  return {
    ...layer, effective: layer.effective ?? {}, models: personal.models,
    personalKeys: Object.keys(personal.declarations), overrides, conflicts: Object.keys(overrides).length,
    files: { 个人: fileState(personal.file), 工程: layer === personal ? null : fileState(layer.file) },
    repoPath: layer === personal ? null : layer.file.path,
  }
}

function attachConfiguration(data, settings) {
  const { personal, registry, repos, defaults } = settings
  if (repos.length !== data.repos.length || !registry.revision || !personal.file.path)
    throw Error('Invalid configuration')
  for (const [index, repo] of data.repos.entries()) {
    const row = repos[index]
    if (row.id !== repo.id || row.host !== repo.host || row.forge !== repo.forge)
      throw Error('Mismatched repository')
    const { effective, sources, tracks } = row.registration
    Object.assign(repo, {
      config: preferences(row.config, personal), tracks, registrationSources: sources,
      allowOffline: effective.allow_offline, allowMerge: effective.allow_mainline_merge,
      allowNoCi: effective.allow_no_ci, track: effective.default_track,
    })
  }
  return Object.assign(data, {
    configScope: settings.scope, recovery: settings.recovery, saveId: settings.generation, lastSave: settings.last_save,
    registry, configPath: registry.path, defaults, personalPath: personal.file.path,
    personalConfig: preferences(personal, personal),
  })
}

function sameSnapshot(data, reply) {
  const same = (a, b) => a.path === b.path && a.revision === b.revision && a.state === b.state
  if (reply.scope !== data.configScope || reply.schema !== 'desktop.v1' || reply.engine_version !== data.version ||
      !same(data.registry, reply.registry) || !same(data.personalConfig.file, reply.personal.file) ||
      data.repos.length !== reply.repos.length) return false
  return data.repos.every((repo, i) => {
    const row = reply.repos[i]
    return row.id === repo.id && row.forge === repo.forge && row.host === repo.host &&
      same(repo.config.file, row.config.file)
  })
}

function originals(data, reply) {
  if (!sameSnapshot(data, reply) || reply.hints.layer !== 'personal') return null
  const repos = []
  for (const row of reply.repos) {
    const [team, local] = row.hints
    if (team.layer !== 'team' || local.layer !== 'local') return null
    repos.push({ project: row.config.file, team, local })
  }
  return { library: { personal: reply.personal.file, hints: reply.hints }, repos }
}

module.exports = { attachConfiguration, originals, sameSnapshot }

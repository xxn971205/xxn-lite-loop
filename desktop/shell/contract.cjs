const schema = require('../../src/xxn_lite_loop/schemas/status.v1.schema.json')
const follow = schema.$defs.FollowSummary
const desktopDefs = {
  ...schema.$defs,
  FollowSummary: {
    ...follow,
    required: follow.required.filter(key => key !== 'summaries_count' && key !== 'commitments_count'),
  },
}

function matches(value, rule) {
  if (rule.$ref) return matches(value, desktopDefs[rule.$ref.split('/').pop()])
  if (rule.oneOf) return rule.oneOf.filter(part => matches(value, part)).length === 1
  if (Object.hasOwn(rule, 'const') && value !== rule.const) return false
  if (rule.enum && !rule.enum.includes(value)) return false
  const kind = value === null ? 'null' : Array.isArray(value) ? 'array' : typeof value
  const types = [rule.type].flat()
  if (rule.type && !types.includes(kind) && !(types.includes('integer') && Number.isInteger(value))) return false
  if (kind === 'number' && value < rule.minimum) return false
  if (kind === 'array' && rule.items) return value.every(item => matches(item, rule.items))
  if (kind !== 'object') return true
  if (rule.required?.some(key => !Object.hasOwn(value, key))) return false
  return Object.entries(value).every(([key, v]) => {
    const field = Object.hasOwn(rule.properties || {}, key) ? rule.properties[key] : rule.additionalProperties
    return field === undefined || field === true || (field !== false && matches(v, field))
  })
}

function validate(status, history) {
  if (!matches(status, schema) || status.filter.include_ended !== history ||
      status.filter.issue || status.filter.group || status.filter.repos ||
      status.summary.total_issues !== status.issues.length) throw Error('Invalid status.v1')
}

module.exports = { validate }

// Check the proposed old values, then save the person and proposal together.
routerAdd('POST', '/api/talent/proposals/approve', (c) => {
  c.response().header().set('Cache-Control', 'no-store')
  const info = $apis.requestInfo(c)
  if (!info.admin && !info.authRecord) return c.json(401, {error: 'authentication_required'})
  const data = info.data
  const plain = v => v !== null && typeof v === 'object' && !Array.isArray(v)
  const canonical = v => {
    if (v === null || typeof v !== 'object') return JSON.stringify(v)
    if (Array.isArray(v)) return '[' + v.map(canonical).join(',') + ']'
    return '{' + Object.keys(v).sort().map(k => JSON.stringify(k) + ':' + canonical(v[k])).join(',') + '}'
  }
  const editable = [
    'full_name', 'honorifics', 'preferred_name', 'gender', 'estimated_age',
    'nationality', 'location', 'current_primary_role', 'current_primary_org',
    'career_stage', 'years_total_experience', 'years_in_current_role',
    'industry_experience_raw', 'career_trajectory_summary', 'education_summary',
    'key_qualifications', 'notable_achievements', 'media_visibility',
    'public_presence_level', 'availability_signal', 'data_quality',
    'is_chairman', 'is_csuite', 'is_senior_mgmt', 'is_ne_director',
    'is_board_member', 'is_gov', 'num_current_boards', 'num_past_boards',
    'num_employers', 'risk_level', 'risk_notes', 'source_linkedin',
  ]
  if (!/^[a-z0-9]{15}$/.test(data.proposal_id || '') ||
      typeof data.expected_updated !== 'string' || !data.expected_updated ||
      typeof data.expected_slug !== 'string' || !data.expected_slug ||
      !plain(data.expected_changes) || typeof data.reviewer !== 'string' || data.reviewer.length > 200) {
    return c.json(400, {error: 'proposal_baseline_required'})
  }
  let status = 200, result
  $app.dao().runInTransaction(dao => {
    const fail = (code, error) => { status = code; result = {error} }
    let actor
    if (info.admin) {
      actor = 'admins:' + dao.findAdminById(info.admin.id).id
    } else {
      if (info.authRecord.collection().name !== 'users') return fail(403, 'admin_required')
      const user = dao.findRecordById('users', info.authRecord.id)
      if (user.getString('role') !== 'admin') return fail(403, 'admin_required')
      actor = 'users:' + user.id
    }
    if (dao.findCollectionsByType('base').some(col => col.name === 'entity_write_state')) {
      const states = dao.findRecordsByFilter('entity_write_state', 'id = "v2state00000001"', '', 1, 0)
      if (!states.length || states[0].getString('mode') !== 'legacy') return fail(409, 'legacy_writer_disabled_in_v2')
    }
    const proposals = dao.findRecordsByFilter('talent_proposals', 'id = {:id}', '', 1, 0, {id: data.proposal_id})
    if (!proposals.length) return fail(404, 'proposal_not_found')
    const proposal = proposals[0]
    if (proposal.getString('status') !== 'pending') return fail(409, 'proposal_not_pending')
    const changes = JSON.parse(String(proposal.get('changes')) || 'null')
    const exported = JSON.parse(JSON.stringify(proposal.publicExport()))
    if (exported.updated !== data.expected_updated || proposal.getString('slug') !== data.expected_slug ||
        canonical(changes) !== canonical(data.expected_changes)) return fail(409, 'proposal_changed')
    if (!plain(changes) || !Object.keys(changes).length) return fail(400, 'empty_changes')
    const fields = Object.keys(changes)
    if (fields.some(k => !editable.includes(k) || !plain(changes[k]) ||
        !Object.prototype.hasOwnProperty.call(changes[k], 'old') ||
        !Object.prototype.hasOwnProperty.call(changes[k], 'new'))) return fail(400, 'invalid_changes')
    const people = dao.findRecordsByFilter('people', 'slug = {:slug}', '', 2, 0, {slug: data.expected_slug})
    if (people.length !== 1) return fail(409, 'person_not_unique')
    const person = people[0]
    const current = JSON.parse(JSON.stringify(person.publicExport()))
    const patch = {}
    for (const field of fields) {
      const schemaField = person.collection().schema.getFieldByName(field)
      if (!schemaField) return fail(400, 'unknown_field')
      const value = schemaField.type === 'json' ? JSON.parse(String(person.get(field)) || 'null') : current[field]
      if (canonical(value) !== canonical(changes[field].old)) return fail(409, 'person_baseline_changed')
      patch[field] = changes[field].new
    }
    const now = new Date().toISOString()
    patch.is_manually_edited = true
    patch.last_manual_edit = now
    patch.last_manual_edit_by = actor
    if (person.collection().schema.getFieldByName('revision')) patch.revision = person.getInt('revision') + 1
    const save = (record, values) => {
      const form = new RecordUpsertForm($app, record)
      form.setDao(dao)
      form.loadData(values)
      form.submit()
    }
    save(person, patch)
    // Do not catch save errors here. A failed proposal save must roll back the person update.
    save(proposal, {status: 'approved', reviewed_by: actor, reviewed_at: now, review_note: data.reviewer})
    result = {outcome: 'applied', applied: Object.keys(patch), slug: data.expected_slug, proposal_id: proposal.id}
  })
  return c.json(status, result)
})

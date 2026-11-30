/** Isolated rehearsal ONLY. Not in the production pb_hooks directory. */
routerAdd('POST', '/api/talent/migration/shadow-person', (c) => {
  const canonical = (v) => {
    if (v === null || typeof v !== 'object') return JSON.stringify(v)
    if (Array.isArray(v)) return '[' + v.map(canonical).join(',') + ']'
    return '{' + Object.keys(v).sort().map(k => JSON.stringify(k) + ':' + canonical(v[k])).join(',') + '}'
  }
  const jsonField = (record, key) => {
    const value = String(record.get(key))
    return value && value !== 'null' ? JSON.parse(value) : null
  }
  const info = $apis.requestInfo(c)
  const d = info.data
  let result
  try {
    $app.dao().runInTransaction((dao) => {
      const markers = dao.findRecordsByFilter('talent_migration_sandbox', 'purpose = "relational-shadow-only"', '', 2, 0)
      if (markers.length !== 1) throw new Error('sandbox marker required')
      const batch = dao.findRecordById('migration_batches', d.batch_id)
      if (batch.getString('authority_mode') !== 'legacy' || batch.getString('manifest_sha256') !== d.manifest_sha256) throw new Error('batch mismatch')
      let prior = null
      try { prior = dao.findRecordById('migration_checkpoints', d.checkpoint_id) } catch (_) {}
      if (prior) {
        if (prior.getString('payload_sha256') !== d.payload_sha256 || prior.getString('person') !== d.person_id) throw new Error('checkpoint conflict')
        result = {outcome:'already_applied', histories:prior.getInt('history_count')}
        return
      }
      const person = dao.findRecordById('people', d.person_id)
      if (person.getString('updated') !== d.expected_updated || canonical(jsonField(person, 'roles')) !== canonical(JSON.parse(d.expected_roles_json))) throw new Error('person baseline changed')
      if (!Array.isArray(d.histories) || d.histories.length > 500) throw new Error('bounded person payload required')
      const source = dao.findRecordById('sources', d.source_id)
      if (source.getString('content_sha256') !== batch.getString('snapshot_sha256') || source.getString('source_kind') !== 'legacy_import') throw new Error('source mismatch')
      const hc = dao.findCollectionByNameOrId('person_history')
      const ec = dao.findCollectionByNameOrId('record_evidence')
      const seen = {}
      for (const entry of d.histories) {
        const row = entry.record
        if (row.person !== d.person_id || row.verification_status !== 'legacy_unverified' || row.last_verified_at || row.first_observed_at || !row.migration_key || seen[row.id]) throw new Error('invalid legacy history')
        if (row.company) dao.findRecordById('organisations', row.company)
        if ((row.company_resolution === 'resolved') !== Boolean(row.company)) throw new Error('company resolution mismatch')
        if (!/^[a-z0-9]{15}$/.test(row.id) || !/^[a-z0-9]{15}$/.test(entry.evidence_id)) throw new Error('invalid record id')
        if (canonical(JSON.parse(entry.legacy_payload_json)) !== canonical(row.legacy_payload)) throw new Error('raw payload mismatch')
        seen[row.id] = true
        const record = new Record(hc)
        record.set('id', row.id)
        for (const key of Object.keys(row)) if (key !== 'id') record.set(key, row[key])
        // Text preserves numbers beyond JavaScript's exact range and all raw payload values.
        record.set('legacy_payload_json', entry.legacy_payload_json)
        dao.saveRecord(record)
        const evidence = new Record(ec)
        evidence.set('id', entry.evidence_id)
        evidence.set('source', d.source_id)
        evidence.set('history', row.id)
        evidence.set('field_path', 'legacy_payload')
        evidence.set('raw_value', row.legacy_payload)
        evidence.set('claim_status', 'legacy_unverified')
        evidence.set('extraction_method', 'shadow_migration')
        evidence.set('extraction_version', '1')
        evidence.set('dedup_key', entry.evidence_key)
        dao.saveRecord(evidence)
      }
      const checkpoint = new Record(dao.findCollectionByNameOrId('migration_checkpoints'))
      checkpoint.set('id', d.checkpoint_id)
      checkpoint.set('batch', d.batch_id)
      checkpoint.set('person', d.person_id)
      checkpoint.set('checkpoint_key', d.checkpoint_key)
      checkpoint.set('payload_sha256', d.payload_sha256)
      checkpoint.set('history_count', d.histories.length)
      checkpoint.set('legacy_person_json', d.legacy_person_json)
      checkpoint.set('exceptions', d.exceptions)
      dao.saveRecord(checkpoint)
      result = {outcome:'applied', histories:d.histories.length}
    })
    return c.json(200, result)
  } catch (e) {
    return c.json(409, {error:String(e)})
  }
}, $apis.requireAdminAuth())

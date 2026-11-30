/** Apply reviewed role changes atomically with idempotent retries.
 * Requires a named users account; legacy PocketBase admin tokens are rejected.
 * The server derives roles from stored data and the reviewed diff.
 * Revalidate JSVM APIs before upgrading beyond PocketBase 0.22.x.
 */

routerAdd("POST", "/api/talent/apply-role-decision", (c) => {
  // Every helper must live INSIDE this handler. PocketBase executes route handlers in a separate
  // pooled goja runtime from the file's top-level scope, so file-level function declarations are
  // not in scope here and raise "ReferenceError: <name> is not defined" at request time.

  // Deterministic serialisation (recursively key-sorted) so baseline and role comparisons do not
  // depend on key order, which differs between Go's JSON encoder and the client's.
  const canonical = (value) => {
    if (value === undefined) return "null"
    if (value === null || typeof value !== "object") return JSON.stringify(value)
    if (Array.isArray(value)) return "[" + value.map(canonical).join(",") + "]"
    return "{" + Object.keys(value).sort().map(function (k) {
      return JSON.stringify(k) + ":" + canonical(value[k])
    }).join(",") + "}"
  }

  // A `json` field read back through the JSVM is types.JsonRaw - a BYTE array. Array.isArray() is
  // true for it, so treating record.get("roles") as the roles array silently yields bytes. Always
  // go through String() + JSON.parse.
  const readJsonField = (record, field) => {
    const raw = record.get(field)
    if (raw === null || raw === undefined) return null
    const text = String(raw)
    if (!text || text === "null") return null
    try {
      return JSON.parse(text)
    } catch (e) {
      return undefined // signals unparsable stored content
    }
  }

  const isPlainObject = (value) =>
    value !== null && typeof value === "object" && !Array.isArray(value)

  const validEvidenceUrls = (value) => {
    if (!Array.isArray(value)) return false
    for (const url of value) {
      if (typeof url !== "string") return false
      if (url.indexOf("http://") !== 0 && url.indexOf("https://") !== 0) return false
    }
    return true
  }

  // Before the relational schema exists, the legacy writer retains its old behaviour.
  // Once installed, only an explicit legacy state permits it. Recheck in the transaction.
  const hasV2StateCollection = (dao) => {
    // The list API returns [] when absent and throws on a database error. Do not
    // mistake an arbitrary lookup failure for a pre-migration database.
    const collections = dao.findCollectionsByType('base')
    for (const collection of collections) {
      if (collection.name === 'entity_write_state') return true
    }
    return false
  }
  if (hasV2StateCollection($app.dao())) {
    let v2state = null
    try { v2state = $app.dao().findRecordById('entity_write_state', 'v2state00000001') } catch (_) {}
    if (!v2state || v2state.getString('mode') !== 'legacy') {
      return c.json(409, {error: 'legacy_writer_disabled_in_v2'})
    }
  }

  const info = $apis.requestInfo(c)
  const auth = info.authRecord

  if (!auth) {
    return c.json(401, { error: "unauthenticated" })
  }
  if (auth.collection().name !== "users" || auth.getString("role") !== "admin") {
    return c.json(403, { error: "forbidden: reviewer account requires role=admin" })
  }

  const data = info.data
  const requiredFields = ["person_id", "org_id", "expected_revision", "expected_roles",
    "idempotency_key", "operation", "after", "evidence_urls", "role_decision_ref"]
  for (const field of requiredFields) {
    if (data[field] === undefined || data[field] === null) {
      return c.json(400, { error: "missing required field: " + field })
    }
  }
  if (!["add_role", "change_title", "end_role"].includes(data.operation)) {
    return c.json(400, { error: "invalid operation" })
  }
  if (!Array.isArray(data.expected_roles)) {
    return c.json(400, { error: "expected_roles must be an array" })
  }
  for (const role of data.expected_roles) {
    if (!isPlainObject(role)) {
      return c.json(400, { error: "expected_roles entries must be objects" })
    }
  }
  if (!isPlainObject(data.after)) {
    return c.json(400, { error: "after must be a role object" })
  }
  if (data.operation === "add_role") {
    if (data.before !== undefined && data.before !== null) {
      return c.json(400, { error: "add_role must not carry a before role" })
    }
  } else if (!isPlainObject(data.before)) {
    return c.json(400, { error: data.operation + " requires a before role object" })
  }
  // Automated loader and legacy callers share the same field-preservation contract.
  if (data.after.org_id !== data.org_id || typeof data.after.role_title !== "string" || !data.after.role_title.trim()) {
    return c.json(400, {error:"role organisation and title are required"})
  }
  if (data.operation !== "add_role") {
    const allowed = data.operation === "change_title"
      ? ["role_title", "effective_on", "evidence_urls", "last_checked_at"]
      : ["is_current", "status", "effective_to", "evidence_urls", "last_checked_at"]
    const keys = Object.keys(data.before).concat(Object.keys(data.after))
    for (const key of keys) {
      if (!allowed.includes(key) && canonical(data.before[key]) !== canonical(data.after[key])) {
        return c.json(400, {error:"operation changes unrelated role field: " + key})
      }
    }
    if (data.before.org_id !== data.org_id) return c.json(400, {error:"organisation mismatch"})
    if (data.operation === "end_role" && (data.after.is_current !== false || data.after.status !== "ended")) {
      return c.json(400, {error:"end_role requires an ended role"})
    }
  }
  if (!validEvidenceUrls(data.evidence_urls)) {
    return c.json(400, { error: "evidence_urls must be a list of HTTP(S) URLs" })
  }
  if (typeof data.expected_revision !== "number" || data.expected_revision % 1 !== 0) {
    return c.json(400, { error: "expected_revision must be an integer" })
  }
  if (typeof data.idempotency_key !== "string" || !data.idempotency_key) {
    return c.json(400, { error: "idempotency_key must be a non-empty string" })
  }

  // Semantic identity of this operation. A retry must present the same one; a different payload
  // reusing a spent key is a caller bug and is refused rather than silently replayed.
  const fingerprint = $security.sha256(canonical({
    person_id: data.person_id,
    org_id: data.org_id,
    operation: data.operation,
    before: data.before === undefined ? null : data.before,
    after: data.after,
    expected_revision: data.expected_revision,
    expected_roles: data.expected_roles,
    role_decision_ref: data.role_decision_ref,
  }))

  let httpStatus = 200
  let body = null

  $app.dao().runInTransaction((txDao) => {
    if(hasV2StateCollection(txDao)){
      let v2State=null;try{v2State=txDao.findRecordById('entity_write_state','v2state00000001')}catch(_){}
      if(!v2State||v2State.getString('mode')!=='legacy')throw new ForbiddenError('legacy role writer disabled; use v2 transaction');
    }
    let existingAudit = null
    try {
      existingAudit = txDao.findFirstRecordByFilter(
        "apply_audit", "idempotency_key = {:k}", { k: data.idempotency_key })
    } catch (e) {
      existingAudit = null
    }
    if (existingAudit) {
      // A matching key for a DIFFERENT person is a hash collision or a key-reuse bug, never a
      // legitimate retry - fail loudly instead of silently replaying someone else's outcome.
      if (existingAudit.getString("person_id") !== data.person_id) {
        throw new Error("idempotency_key collision across different person_id")
      }
      if (existingAudit.getString("request_fingerprint") !== fingerprint) {
        httpStatus = 409
        body = {
          outcome: "idempotency_mismatch", reused: true, audit_id: existingAudit.id,
          error: "idempotency_key already used for a different operation; " +
                 "re-review to obtain a fresh key",
        }
        return null
      }
      const outcome = existingAudit.getString("outcome")
      httpStatus = outcome === "applied" ? 200 : 409
      body = {
        outcome: outcome,
        reused: true,
        audit_id: existingAudit.id,
        new_revision: existingAudit.get("new_revision"),
      }
      return null
    }

    // Fail closed if the schema migration has not been applied: without a `revision` field the
    // compare-and-swap counter silently never persists, so every apply would see 0 and match.
    const peopleCollection = txDao.findCollectionByNameOrId("people")
    if (!peopleCollection.schema.getFieldByName("revision")) {
      throw new Error("people.revision field is missing; run scripts/migrate_role_apply_schema.py first")
    }

    const person = txDao.findRecordById("people", data.person_id)
    const auditCollection = txDao.findCollectionByNameOrId("apply_audit")
    const audit = new Record(auditCollection)
    audit.set("idempotency_key", data.idempotency_key)
    audit.set("person_id", data.person_id)
    audit.set("org_id", data.org_id)
    audit.set("role_decision_ref", data.role_decision_ref)
    audit.set("reviewer_id", auth.id)
    audit.set("operation", data.operation)
    audit.set("before", data.before === undefined ? null : data.before)
    audit.set("after", data.after)
    audit.set("evidence_urls", data.evidence_urls)
    audit.set("base_revision", data.expected_revision)
    audit.set("request_fingerprint", fingerprint)

    const conflict = (reason, extra) => {
      audit.set("outcome", "conflict")
      audit.set("error", reason)
      txDao.saveRecord(audit)
      httpStatus = 409
      body = Object.assign({ outcome: "conflict", reused: false, reason: reason, audit_id: audit.id }, extra || {})
      return null
    }

    const currentRevision = person.getInt("revision")
    if (currentRevision !== data.expected_revision) {
      return conflict("revision_changed", { current_revision: currentRevision })
    }

    const storedRoles = readJsonField(person, "roles")
    if (storedRoles === undefined) {
      return conflict("stored_roles_unparsable")
    }
    const currentRoles = storedRoles === null ? [] : storedRoles
    if (!Array.isArray(currentRoles)) {
      return conflict("stored_roles_not_an_array")
    }
    // Content baseline: any change made through ANY other write path (admin UI, existing edit
    // tools, a direct PATCH) invalidates the reviewed baseline even though it never touched the
    // revision counter.
    if (canonical(currentRoles) !== canonical(data.expected_roles)) {
      return conflict("baseline_roles_changed")
    }

    if (person.getBool("is_manually_edited")) return conflict("manual_record_protected")
    let newRoles
    if (data.operation === "add_role") {
      newRoles = currentRoles.concat([data.after])
    } else {
      const target = canonical(data.before)
      const matches = []
      for (let i = 0; i < currentRoles.length; i++) {
        if (canonical(currentRoles[i]) === target) matches.push(i)
      }
      if (matches.length !== 1) {
        return conflict("before_role_not_uniquely_matched", { matches: matches.length })
      }
      newRoles = currentRoles.slice()
      if (data.operation === "end_role" || data.operation === "change_title") {
        newRoles[matches[0]] = data.after
      }
    }

    person.set("roles", newRoles)
    person.set("revision", currentRevision + 1)
    txDao.saveRecord(person)

    audit.set("outcome", "applied")
    audit.set("new_revision", currentRevision + 1)
    txDao.saveRecord(audit)

    httpStatus = 200
    body = {
      outcome: "applied", reused: false, new_revision: currentRevision + 1,
      audit_id: audit.id, roles_count: newRoles.length,
    }
    return null
  })

  if (body === null) {
    // Defensive: never return an empty 200 if the transaction body failed to produce a result.
    return c.json(500, { error: "apply produced no outcome" })
  }
  return c.json(httpStatus, body)
})

// Legacy monthly/enrichment record writes use the same transaction boundary as
// reviewed roles. Never fall back to REST PATCH when this route is unavailable.
// Admin-only, matching the loader's existing credential; v2/frozen stays locked.
routerAdd('POST', '/api/talent/monthly-record', (c) => {
  const data = $apis.requestInfo(c).data
  const plain = v => v !== null && typeof v === 'object' && !Array.isArray(v)
  const canonical = v => {
    if (v === null || typeof v !== 'object') return JSON.stringify(v)
    if (Array.isArray(v)) return '[' + v.map(canonical).join(',') + ']'
    return '{' + Object.keys(v).sort().map(k => JSON.stringify(k)+':'+canonical(v[k])).join(',') + '}'
  }
  if (!['people', 'person_history', 'deletions', 'organisations'].includes(data.collection) ||
      !['create', 'update'].includes(data.action) || !/^[a-z0-9]{15}$/.test(data.id || '') ||
      !plain(data.fields) || !Object.keys(data.fields).length) {
    return c.json(400, {error: 'invalid_monthly_record'})
  }
  const keys = Object.keys(data.fields)
  if (data.collection === 'organisations' && (data.action !== 'update' ||
      keys.some(k => !['name', 'full_name'].includes(k) ||
        typeof data.fields[k] !== 'string' || !data.fields[k].trim()))) {
    return c.json(400, {error: 'organisation_name_update_only'})
  }
  if (keys.some(k => ['id','created','updated','revision','collectionId','collectionName','expand'].includes(k))) {
    return c.json(400, {error: 'protected_field'})
  }
  if (data.action === 'update' && (!Number.isSafeInteger(data.expected_revision) || data.expected_revision < 0 ||
      typeof data.expected_updated !== 'string' || !data.expected_updated || !plain(data.before) ||
      canonical(Object.keys(data.before).sort()) !== canonical(keys.slice().sort()))) {
    return c.json(400, {error: 'exact_baseline_required'})
  }
  let status = 200, result
  $app.dao().runInTransaction(dao => {
    if (dao.findCollectionsByType('base').some(col => col.name === 'entity_write_state')) {
      let state
      try { state = dao.findRecordById('entity_write_state', 'v2state00000001') } catch (_) {}
      if (!state || state.getString('mode') !== 'legacy') {
        status = 409; result = {error: 'legacy_writer_disabled_in_v2'}; return
      }
    }
    const collection = dao.findCollectionByNameOrId(data.collection)
    if (keys.some(k => !collection.schema.getFieldByName(k))) {
      status = 400; result = {error: 'unknown_field'}; return
    }
    let record
    // Only an empty result means absence; database errors propagate.
    const rows = dao.findRecordsByFilter(data.collection, 'id = {:id}', '', 1, 0, {id: data.id})
    record = rows.length ? rows[0] : null
    const values = record ? JSON.parse(JSON.stringify(record.publicExport())) : null
    if (record) {
      for (const k of keys) {
        if (collection.schema.getFieldByName(k).type === 'json') {
          const raw = record.get(k)
          values[k] = raw == null || !String(raw) ? null : JSON.parse(String(raw))
        }
      }
    }
    const equals = fields => Object.keys(fields).every(k => canonical(values[k]) === canonical(fields[k]))
    if (data.action === 'create') {
      if (record) {
        status = equals(data.fields) ? 200 : 409
        result = {outcome: status === 200 ? 'already_applied' : 'conflict'}; return
      }
      record = new Record(collection); record.set('id', data.id)
    } else {
      if (!record || !collection.schema.getFieldByName('revision')) {
        status = 409; result = {error: 'record_or_revision_missing'}; return
      }
      if (data.collection === 'organisations' && record.getBool('is_manually_edited')) {
        status = 409; result = {error: 'manual_record_protected'}; return
      }
      const revision = record.getInt('revision')
      if (revision === data.expected_revision + 1 && equals(data.fields)) {
        result = {outcome: 'already_applied', revision}; return
      }
      if (revision !== data.expected_revision || values.updated !== data.expected_updated || !equals(data.before)) {
        status = 409; result = {outcome: 'conflict', error: 'baseline_changed'}; return
      }
      record.set('revision', revision + 1)
    }
    for (const k of keys) record.set(k, data.fields[k])
    dao.saveRecord(record)
    result = {outcome: 'applied', revision: record.getInt('revision')}
  })
  return c.json(status, result)
}, $apis.requireAdminAuth())

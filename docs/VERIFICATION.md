# Verification

Supported enrichment and automatic role-loading paths check both the source evidence and the claim. A model score alone does not authorise a database write.

## Source checks

The quote must appear in the saved capture and support the proposed value. The source must be allowed for that fact type. PDF checks use the exact recorded physical page. Identity, freshness and role-scope checks remain separate requirements.

Jev receives the public person name, claim and captured context. The configured model is `jev-latest`; the pass threshold is **0.8**. Source checks must pass even when the score is high.

## Held facts

A fact remains held when its score is low or invalid, credentials are unavailable without a matching cached evaluation, context is missing, retries fail, or a source rule rejects it. Changing the identity, claim, URL, PDF page, capture, quote or metadata invalidates the previous receipt.

Held facts include a reason and do not prevent unrelated passing facts from proceeding. Correct the claim or citation using the original source and verify again. Identical claims reuse the cached result, including low scores. There is no manual score override.

Evidence that requires visual interpretation remains held when the captured text cannot support the value.

## Receipt validation

Receipts bind the policy, model question, threshold, identity, complete fact, context and claim. The binding is checked during export, planning and application. Regenerate a plan when its content or verification contract changes.

Hashes detect changed or corrupted local artifacts. They do not protect against someone who can rewrite both the artifact and its hash.

## Retries

Successful evaluations, including low scores, are cached. Transient failures allow up to three attempts, with a 30-second timeout per request. Authentication errors stop the evaluation.

Provider credentials and failed response bodies are not written to receipts. Internal record IDs and paths remain in local audit data rather than the provider request.

## Commands

Set `TYPESAFE_API_KEY` in the verification process environment. For an existing Bursa research batch:

```powershell
python scripts/verify_enrichment.py var/research/results/bursa-facts.jsonl --bursa-store var/bursa
python scripts/build_signoff.py var/research --results bursa-facts
python -m talent_ingest.enrichment_load plan --decisions var/research/signoff-decisions.json --db var/research/data.db --out var/research/plan.json
```

These commands require captured inputs and a local database copy. Verification does not load PocketBase. The sign-off page displays held facts but disables their approval. The planner and loader validate receipts again.

For automatic role changes, `verify_and_load.py --verify-only` runs verification without database writes. It can still call the provider and incur charges. Unsupported adapters remain held.

## Tests

Tests use synthetic captures and mocked responses to cover scores, malformed responses, retries, exact PDF pages, changed claims and stale plans. They do not spend verification credits or use production PocketBase.

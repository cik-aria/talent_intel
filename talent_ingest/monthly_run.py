"""Monthly scan run tracking: one run per calendar month, run-level locking so a manual
invocation and a timer-triggered one can never process the same month concurrently, per-company
job status with bounded retries, and resumable progress across a crash or restart.

Local JSON only (var/jobs/monthly/<month>/) - this is operational/ETL-staging bookkeeping, not
canonical data. PocketBase remains the sole canonical database (docs/DATA_PIPELINE.md);
nothing in this module writes to it.

Deliberately scoped to run/job tracking only - it does not itself know how to fetch, extract, or
review anything. The caller supplies a per-company callable (job_fn); this module only decides
WHICH companies still need that callable invoked, how many times to retry a failure, and prevents
two processes from claiming the same run at once. See scripts/monthly_scan.py for the one
production use of this module today (source-fetch/refresh only - see that script's docstring for
exactly what it does and does not cover)."""
import json
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import uuid4

from .artifacts import atomic_json, utc_now

SCHEMA_VERSION = 1
DEFAULT_MAX_ATTEMPTS = 3


def month_key(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m')


def _month_dir(jobs_root, month):
    return Path(jobs_root).resolve() / 'monthly' / month


def _run_path(jobs_root, month):
    return _month_dir(jobs_root, month) / 'run.json'


def _lock_path(jobs_root, month):
    return _month_dir(jobs_root, month) / 'run.lock'


class RunLockedError(RuntimeError):
    """Raised when another process already holds the lock for this month's run."""


class RunLock:
    """Atomic, crash-safe run lock using exclusive file creation (O_CREAT|O_EXCL) - the same
    primitive OS-level file locks rely on, no third-party dependency needed for a single-worker
    setup. A held lock survives a crash of the process that created it (unlike an in-process
    lock, e.g. a threading.Lock), which is exactly the point - but that also means a lock left by
    a genuinely dead process must be removed by an operator by hand; this class does not attempt
    to detect or break a "stale" lock automatically, since guessing wrong about whether the other
    process is actually dead risks two workers touching the same run at once, which is precisely
    what this lock exists to prevent."""

    def __init__(self, jobs_root, month):
        self.path = _lock_path(jobs_root, month)

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise RunLockedError(
                f"monthly run for {self.path.parent.name} is already locked (held by another "
                f"process, or a stale lock left by a crash - remove {self.path} by hand only "
                f"after confirming no other process is actually running this month's scan)")
        with os.fdopen(fd, 'w') as f:
            f.write(utc_now())
        return self

    def __exit__(self, exc_type, exc, tb):
        self.path.unlink(missing_ok=True)
        return False


def get_or_create_run(jobs_root, companies, *, month=None):
    """Idempotent: the first call for a given month creates the run - one job per company,
    deduplicated by org_id (a company appearing twice in `companies` collapses to one job; later
    duplicates are dropped, not merged). Every subsequent call for the SAME month returns the
    EXISTING run unchanged, even if `companies` differs from what was passed the first time - a
    run's company set is fixed at creation. This is deliberate: it is what makes "running the
    timer twice produces one logical monthly run, not duplicate work" true without any special
    dedup logic at the call site, and it matches the research doc's own acceptance test that a
    new month must be distinct from retrying the previous month's run. A company added mid-month
    (or a changed website) only takes effect starting the NEXT month's run.

    `companies` is an iterable of dicts with at least `org_id` and `company`; `website` and
    `leadership_url` are carried through into each job record for the caller's job_fn to use, but
    this module never inspects their values.

    Any job still marked 'running' when an existing run is reloaded is reset to 'queued' before
    being returned. RunLock guarantees only one process ever holds a given month's run at a time,
    so a 'running' job found here can only mean the previous holder crashed mid-job - not a job in
    flight right now - and pending_jobs() alone would otherwise leave it stuck forever (neither
    finished nor retried)."""
    month = month or month_key()
    path = _run_path(jobs_root, month)
    if path.exists():
        run = json.loads(path.read_text(encoding='utf-8'))
        stale = [j for j in run['jobs'].values() if j['status'] == 'running']
        if stale:
            for j in stale:
                j['status'] = 'queued'
                j['updated_at'] = utc_now()
            _save_run(jobs_root, run)
        return run
    jobs = {}
    for c in companies:
        org_id = c['org_id']
        if org_id in jobs:
            continue
        jobs[org_id] = {
            'org_id': org_id, 'company': c['company'], 'website': c.get('website', ''),
            'leadership_url': c.get('leadership_url', ''),
            'status': 'queued', 'attempts': 0, 'last_error': None, 'result': None,
            'updated_at': utc_now(),
        }
    run = {'schema_version': SCHEMA_VERSION, 'month': month, 'run_id': uuid4().hex,
          'created_at': utc_now(), 'jobs': jobs}
    atomic_json(path, run)
    return run


def _save_run(jobs_root, run):
    atomic_json(_run_path(jobs_root, run['month']), run)


def pending_jobs(run):
    """Jobs that still need work: 'queued' or 'failed_retryable' (i.e. failed but still within
    its attempt budget). Never includes 'succeeded' or 'failed_terminal' - this is what makes
    resuming an interrupted run cheap: only unfinished work is redone, not the whole run."""
    return [j for j in run['jobs'].values() if j['status'] in ('queued', 'failed_retryable')]


def run_job(jobs_root, run, org_id, job_fn, *, max_attempts=DEFAULT_MAX_ATTEMPTS):
    """Invoke job_fn(job) for one company's job record and update its status. Persists the run
    after every single job, not batched at the end - a crash mid-run loses at most the one
    in-flight job's progress, never the jobs already marked succeeded. job_fn should return a
    JSON-serialisable dict describing the outcome on success, or raise on failure; the actual
    fetch/extract/whatever-the-caller-needs work is entirely job_fn's responsibility - this
    function only tracks whether it succeeded and how many times it's been tried."""
    job = run['jobs'][org_id]
    job['status'] = 'running'
    job['attempts'] += 1
    job['updated_at'] = utc_now()
    _save_run(jobs_root, run)
    try:
        result = job_fn(job)
    except Exception as e:
        job['last_error'] = f'{type(e).__name__}: {e}'
        job['status'] = 'failed_retryable' if job['attempts'] < max_attempts else 'failed_terminal'
    else:
        job['status'] = ('failed_retryable' if job['attempts'] < max_attempts else 'failed_terminal') if result.get('retry_required') else 'succeeded'
        job['result'] = result
        job['last_error'] = 'automatic load or cache refresh requires retry' if result.get('retry_required') else None
    job['updated_at'] = utc_now()
    _save_run(jobs_root, run)
    return job


def monthly_report(run):
    """Companies checked/succeeded/failed/pending for this run, as far as THIS module's own scope
    covers. This module knows nothing about extraction, reconciliation, review or publication -
    a caller layering those on top of a job_fn must report those counts separately; do not treat
    this report as the full monthly-maintenance report the research doc describes (section 16
    step 7) unless every one of those steps is actually wired into the job_fn being tracked."""
    jobs = list(run['jobs'].values())
    by_status = {}
    for j in jobs:
        by_status.setdefault(j['status'], []).append(j['org_id'])
    return {
        'month': run['month'], 'run_id': run['run_id'], 'total_companies': len(jobs),
        'succeeded': len(by_status.get('succeeded', [])),
        'failed_terminal': len(by_status.get('failed_terminal', [])),
        'pending': len(by_status.get('queued', [])) + len(by_status.get('failed_retryable', [])),
        'by_status': {status: sorted(org_ids) for status, org_ids in by_status.items()},
    }

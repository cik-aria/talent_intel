"""
admin_server.py â€” Local HTTP API for Talent Intelligence admin operations.

Runs on 127.0.0.1:8099, proxied by Caddy at /api/admin/
Validates every request against PocketBase before executing.

Usage:
    python scripts/admin_server.py
    python scripts/admin_server.py --port 8099
"""

import argparse
import csv
import json
import shlex
import logging
import os
import subprocess
import sys
import threading
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from urllib.request import urlopen, Request
from urllib.error import URLError, HTTPError

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

ROOT           = Path(__file__).resolve().parent.parent
SCRIPTS_DIR    = ROOT / "scripts"
COMPANIES_FILE = ROOT / "config" / "companies.csv"
ENV_FILE       = ROOT / ".env"

sys.path.insert(0, str(ROOT))
from talent_ingest.role_decisions import make_role_template  # noqa: E402 (path must be set up first)

PB_URL  = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
VENV_PY = str(ROOT / ".venv" / "bin" / "python")
if not Path(VENV_PY).exists():
    VENV_PY = sys.executable  # fallback

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)s  %(message)s")
log = logging.getLogger("admin")

# Live job state

_job_lock    = threading.Lock()
_active_job  = None   # {"id": str, "proc": Popen, "log": [str], "done": bool, "rc": int|None}


# Helpers

def _allowed_origins():
    return {o.strip() for o in os.getenv("ADMIN_ALLOWED_ORIGINS", "").split(",") if o.strip()}


def _cors(handler):
    # Only echo an origin the operator listed in ADMIN_ALLOWED_ORIGINS. With the variable unset no
    # cross-origin page may call this server (same-origin use through a proxy is unaffected).
    origin = handler.headers.get("Origin", "")
    if origin and origin in _allowed_origins():
        handler.send_header("Access-Control-Allow-Origin", origin)
        handler.send_header("Vary", "Origin")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")


def _json(handler, code: int, obj: dict):
    body = json.dumps(obj).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    _cors(handler)
    handler.end_headers()
    handler.wfile.write(body)


import time as _time
# Last verified caller metadata for action logging, never cached authorization.
# token -> (role, identity, metadata_expiry); role is "superuser", "admin", or "user".
# Three tiers, not two -- a PB superuser token and an app-level users-collection
# token with role="admin" both count as authenticated, but they are NOT
# equally trusted: /env/keys and /schedule read/write raw API secrets and
# write root-owned systemd unit files, so those stay superuser-only. The
# job-trigger endpoints (/job/refresh, /job/push) only need "admin" -- but
# previously had NO role check at all (just "is this token valid"), meaning
# any authenticated app user, including role="user" accounts, could trigger
# a paid research job via a raw API call. That gap is what the access check prevents.
_token_cache: dict[str, tuple[str, str, float]] = {}  # token -> (role, identity, expiry)
_token_cache_lock = threading.Lock()
TOKEN_TTL = 60  # seconds

# Superuser endpoints first (PB v0.23+ then <=0.22 naming), then the app-level
# users collection. The endpoint that accepts the token determines the base
# tier; for a users-collection token we additionally inspect the returned
# record's own 'role' field to see if it should be promoted to "admin".
_AUTH_ENDPOINTS = (
    ("superuser", "/api/collections/_superusers/auth-refresh"),
    ("superuser", "/api/admins/auth-refresh"),
    ("user",      "/api/collections/users/auth-refresh"),
)

_ROLE_RANK = {"user": 0, "admin": 1, "superuser": 2}


def _verify_token(token: str) -> str | None:
    """Verify a PocketBase bearer token. Returns the resolved tier
    ('superuser', 'admin', or 'user') or None. Revalidates every request so a
    password reset or role change takes effect without a cached-permission grace period.
    Retains fresh caller metadata only for accountability logging - see _token_identity()."""
    now = _time.monotonic()

    for base_role, endpoint in _AUTH_ENDPOINTS:
        try:
            req = Request(
                f"{PB_URL}{endpoint}",
                headers={"Authorization": f"Bearer {token}"},
                method="POST",
            )
            with urlopen(req, timeout=5) as resp:
                if resp.status != 200:
                    continue
                role = base_role
                identity = "unknown"
                try:
                    body = json.loads(resp.read())
                    record = body.get("record") or body.get("admin") or {}
                    identity = record.get("email") or record.get("id") or "unknown"
                    if base_role == "user" and record.get("role") == "admin":
                        role = "admin"
                except Exception:
                    pass  # malformed body -> role stays at base_role, identity "unknown"
                with _token_cache_lock:
                    _token_cache[token] = (role, identity, now + TOKEN_TTL)
                return role
        except Exception as exc:
            log.debug("Token verify %s failed: %s", endpoint, exc)
    with _token_cache_lock:
        _token_cache.pop(token, None)
    log.warning("Token verify failed for all endpoints")
    return None


def _token_identity(token: str | None) -> str:
    """Best-effort human-readable identity for the caller of the current request, for
    accountability logging on actions that write canonical records under the shared
    service-account identity (see /role-decisions/apply). Relies on _verify_token having
    already populated the cache for this token during this request's role check."""
    if not token:
        return "unauthenticated"
    with _token_cache_lock:
        cached = _token_cache.get(token)
    return cached[1] if cached else "unknown"


def _role_at_least(role: str | None, minimum: str) -> bool:
    if role is None:
        return False
    return _ROLE_RANK.get(role, -1) >= _ROLE_RANK[minimum]


def _read_token(handler) -> str | None:
    auth = handler.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:]
    return None


_PB_CACHE_ROOT = (ROOT / "var" / "pb_cache").resolve()


def _require_decision_json_under_pb_cache(decision_path: str) -> Path:
    """Constrain a browser-supplied decision_path to an actual decision.json inside
    var/pb_cache/. Without this, /role-decisions/template is an arbitrary-file-read (any path an
    admin-role token supplies gets parsed as JSON and echoed back or leaks a parse-error message
    revealing the file exists) and /role-decisions/apply is worse - it derives a directory from
    the same field and creates/writes into it. _scan_pending_role_decisions() only ever surfaces
    paths under this tree, so legitimate callers are unaffected by requiring it here too."""
    resolved = Path(decision_path).resolve()
    if resolved.name != "decision.json" or _PB_CACHE_ROOT not in resolved.parents:
        raise ValueError("decision_path must be a decision.json under var/pb_cache/")
    return resolved


def _load_companies() -> list[dict]:
    rows = []
    with open(COMPANIES_FILE, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rows.append(r)
    return rows


def _scan_pending_role_decisions() -> list[dict]:
    """Identity decisions whose role review is not yet done - candidates for
    public/role-review.html's "pick a decision to review" step. Read-only filesystem scan; no
    PocketBase call. A decision.json missing/corrupted is skipped, not raised - one bad file must
    never break the whole listing."""
    results = []
    for path in ROOT.glob("var/pb_cache/*/reviews/*/decisions/*/decision.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("status") != "ready_for_role_review":
            continue
        results.append({
            "decision_path": str(path.resolve()),
            "org_id": data.get("org_id"),
            "created_at": data.get("created_at"),
            "reviewer": data.get("reviewer"),
        })
    results.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return results


def _read_env() -> dict:
    keys = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                keys[k.strip()] = v.strip()
    return keys


def _write_env(updates: dict):
    """Merge updates into .env (create if missing)."""
    existing = {}
    lines = []
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k, _, _ = stripped.partition("=")
                existing[k.strip()] = len(lines)
            lines.append(line)

    for k, v in updates.items():
        if k in existing:
            lines[existing[k]] = f"{k}={v}"
        else:
            lines.append(f"{k}={v}")

    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


# Job runner

def _stream_job(job_id: str, cmd: list[str]):
    """Run cmd in background; stream output into job log."""
    global _active_job
    log.info("Job %s starting: %s", job_id, " ".join(cmd))
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=str(ROOT),
            text=True,
            bufsize=1,
        )
        with _job_lock:
            _active_job["proc"] = proc

        for line in proc.stdout:
            with _job_lock:
                _active_job["log"].append(line.rstrip())
            log.info("[job %s] %s", job_id, line.rstrip())

        proc.wait()
        with _job_lock:
            _active_job["done"] = True
            _active_job["rc"]   = proc.returncode
        log.info("Job %s finished rc=%s", job_id, proc.returncode)
    except Exception as exc:
        with _job_lock:
            _active_job["log"].append(f"ERROR: {exc}")
            _active_job["done"] = True
            _active_job["rc"]   = -1
        log.exception("Job %s crashed", job_id)


def _start_job(job_id: str, cmd: list[str]) -> dict:
    global _active_job
    with _job_lock:
        if _active_job and not _active_job["done"]:
            return {"error": "A job is already running", "job_id": _active_job["id"]}
        _active_job = {"id": job_id, "proc": None, "log": [], "done": False, "rc": None}
    t = threading.Thread(target=_stream_job, args=(job_id, cmd), daemon=True)
    t.start()
    return {"job_id": job_id, "started": True}


# Request handler

class AdminHandler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        log.info(fmt, *args)

    # OPTIONS pre-flight

    def do_OPTIONS(self):
        self.send_response(204)
        _cors(self)
        self.end_headers()

    # GET routes

    def do_GET(self):
        try:
            self._do_GET_inner()
        except Exception as exc:
            log.error("Unhandled error in GET %s: %s", self.path, traceback.format_exc())
            _json(self, 500, {"error": str(exc)})

    def _do_GET_inner(self):
        path = urlparse(self.path).path

        # Health check (no auth)
        if path == "/health":
            return _json(self, 200, {"ok": True})

        # All other GETs require auth
        token = _read_token(self)
        role  = _verify_token(token) if token else None
        if not role:
            return _json(self, 401, {"error": "Unauthorized"})

        if path == "/companies":
            rows = _load_companies()
            return _json(self, 200, {"companies": rows})

        if path == "/role-decisions/pending":
            if not _role_at_least(role, "admin"):
                return _json(self, 403, {"error": "Admin role required"})
            return _json(self, 200, {"decisions": _scan_pending_role_decisions()})

        if path == "/job/status":
            with _job_lock:
                if _active_job is None:
                    return _json(self, 200, {"running": False})
                snap = {
                    "running": not _active_job["done"],
                    "job_id":  _active_job["id"],
                    "log":     list(_active_job["log"]),
                    "done":    _active_job["done"],
                    "rc":      _active_job["rc"],
                }
            return _json(self, 200, snap)

        if path == "/job/log":
            qs = parse_qs(urlparse(self.path).query)
            since = int(qs.get("since", ["0"])[0])
            with _job_lock:
                if _active_job is None:
                    return _json(self, 200, {"lines": [], "done": True, "rc": None})
                lines = list(_active_job["log"][since:])
                snap  = {"lines": lines, "done": _active_job["done"], "rc": _active_job["rc"]}
            return _json(self, 200, snap)

        if path == "/env/keys":
            if not _role_at_least(role, "superuser"):
                return _json(self, 403, {"error": "Superuser token required"})
            env  = _read_env()
            keys = {
                k: ("*" * 8 + v[-4:] if len(v) > 8 else "****")
                for k, v in env.items()
                if k.endswith("_API_KEY") or k.endswith("_KEY")
            }
            return _json(self, 200, {"keys": keys})

        return _json(self, 404, {"error": "Not found"})

    # POST routes

    def do_POST(self):
        try:
            self._do_POST_inner()
        except Exception as exc:
            log.error("Unhandled error in POST %s: %s", self.path, traceback.format_exc())
            _json(self, 500, {"error": str(exc)})

    def _do_POST_inner(self):
        path = urlparse(self.path).path

        token = _read_token(self)
        role  = _verify_token(token) if token else None
        if not role:
            return _json(self, 401, {"error": "Unauthorized"})

        # Read body
        length = int(self.headers.get("Content-Length", 0))
        body   = json.loads(self.rfile.read(length)) if length else {}

        # /job/refresh  (run research + push for one or all orgs)
        if path == "/job/refresh":
            if not _role_at_least(role, "admin"):
                return _json(self, 403, {"error": "Admin role required"})
            batches = body.get("batches")   # list of batch_name strings, or omit for all
            phases  = body.get("phases", [1, 2])
            push    = body.get("push", True)
            if (not isinstance(phases, list) or not phases
                    or any(type(p) is not int or p not in (1, 2, 3, 4) for p in phases)):
                return _json(self, 400, {"error": "phases must be a non-empty list of phase numbers 1-4"})
            if batches is not None and (not isinstance(batches, list)
                                        or any(not isinstance(b, str) for b in batches)):
                return _json(self, 400, {"error": "batches must be a list of batch names"})

            if batches:
                # validate names exist in CSV
                valid = {r["batch_name"] for r in _load_companies()}
                bad   = [b for b in batches if b not in valid]
                if bad:
                    return _json(self, 400, {"error": f"Unknown batch names: {bad}"})

                job_id = "refresh-" + "_".join(batches[:3])
                cmd    = [VENV_PY, str(SCRIPTS_DIR / "run_batch.py"),
                          "--batches"] + batches + ["--all",
                          "--phases", ",".join(str(p) for p in phases)]
            else:
                job_id = "refresh-all"
                cmd    = [VENV_PY, str(SCRIPTS_DIR / "run_batch.py"),
                          "--phases", ",".join(str(p) for p in phases)]

            if push:
                # Refresh only derived reporting caches after ETL research.
                research_cmd = " ".join(shlex.quote(str(a)) for a in cmd)
                sync_cmd     = " ".join(shlex.quote(str(a)) for a in
                                        [VENV_PY, SCRIPTS_DIR / 'refresh_reports.py', '--publish'])
                cmd = ["bash", "-c", f"{research_cmd} && {sync_cmd}"]

            result = _start_job(job_id, cmd)
            return _json(self, 200 if "error" not in result else 409, result)

        # /job/push  (enrich + sync only, no research)
        if path == "/job/push":
            if not _role_at_least(role, "admin"):
                return _json(self, 403, {"error": "Admin role required"})
            cmd    = ["bash", "-c",
                      f"{VENV_PY} {SCRIPTS_DIR / 'refresh_reports.py'} --publish"]
            result = _start_job("refresh-report-cache", cmd)
            return _json(self, 200 if "error" not in result else 409, result)

        # /role-decisions/template  (generate the reviewer's editable rows)
        if path == "/role-decisions/template":
            if not _role_at_least(role, "admin"):
                return _json(self, 403, {"error": "Admin role required"})
            decision_path = body.get("decision_path")
            if not decision_path:
                return _json(self, 400, {"error": "decision_path is required"})
            try:
                resolved = _require_decision_json_under_pb_cache(decision_path)
            except ValueError as exc:
                return _json(self, 400, {"error": str(exc)})
            try:
                template = make_role_template(str(resolved))
            except (ValueError, FileNotFoundError, OSError) as exc:
                return _json(self, 400, {"error": str(exc)})
            return _json(self, 200, template)

        # /role-decisions/apply  (record --live-check, then apply if ready)
        # Shares the background runner with report refresh to prevent overlapping jobs.
        # Uses the configured service reviewer account after checking caller access.
        # The database audit identifies that service account, not the browser user.
        if path == "/role-decisions/apply":
            if not _role_at_least(role, "admin"):
                return _json(self, 403, {"error": "Admin role required"})
            spec = body.get("spec")
            if (not isinstance(spec, dict) or spec.get("schema_version") != 1
                    or not isinstance(spec.get("rows"), list) or not spec.get("decision_path")):
                return _json(self, 400, {"error": "malformed request: expected {spec: {schema_version: 1, "
                                                   "decision_path, rows, ...}, dry_run?: bool}"})
            try:
                resolved = _require_decision_json_under_pb_cache(spec["decision_path"])
            except ValueError as exc:
                return _json(self, 400, {"error": str(exc)})
            decision_dir = resolved.parent
            input_path = decision_dir / "role_decision_inputs" / uuid.uuid4().hex / "input.json"
            try:
                input_path.parent.mkdir(parents=True, exist_ok=True)
                input_path.write_text(json.dumps(spec), encoding="utf-8")
            except OSError as exc:
                return _json(self, 500, {"error": "could not stage role-decision input: " + str(exc)})
            # The apply itself runs under this server's own shared service-reviewer identity, not
            # the caller's - log the actual browser caller here so the audit trail (PocketBase
            # apply row + this log line + the self-reported `reviewer` field) can answer "who
            # triggered this", per the shared-service-account tradeoff in OPERATIONS_RUNBOOK.md.
            log.info("role-decision apply triggered by %s (role=%s) decision=%s dry_run=%s",
                      _token_identity(token), role, resolved, bool(body.get("dry_run")))
            cmd = [VENV_PY, str(SCRIPTS_DIR / "prepare_and_apply_role_decisions.py"),
                   "--input", str(input_path)]
            if body.get("dry_run"):
                cmd.append("--dry-run")
            result = _start_job("role-decision-apply", cmd)
            return _json(self, 200 if "error" not in result else 409, result)

        # /job/cancel
        if path == "/job/cancel":
            with _job_lock:
                if _active_job and not _active_job["done"] and _active_job["proc"]:
                    _active_job["proc"].terminate()
                    return _json(self, 200, {"cancelled": True})
            return _json(self, 200, {"cancelled": False, "reason": "No active job"})

        # /env/keys  (update API keys)
        if path == "/env/keys":
            if not _role_at_least(role, "superuser"):
                return _json(self, 403, {"error": "Superuser token required"})
            updates = body.get("keys", {})
            allowed = {"ANTHROPIC_API_KEY", "PERPLEXITY_API_KEY",
                       "GEMINI_API_KEY", "FIRECRAWL_API_KEY",
                       "DEEPSEEK_API_KEY",
                       "POCKETBASE_ADMIN_EMAIL", "POCKETBASE_ADMIN_PASSWORD",
                       "POCKETBASE_URL"}
            bad = [k for k in updates if k not in allowed]
            if bad:
                return _json(self, 400, {"error": f"Disallowed keys: {bad}"})
            _write_env(updates)
            return _json(self, 200, {"saved": list(updates.keys())})

        # /schedule  (set/disable systemd timer)
        if path == "/schedule":
            if not _role_at_least(role, "superuser"):
                return _json(self, 403, {"error": "Superuser token required"})
            freq = body.get("freq", "")  # "daily" | "weekly" | "monthly" | ""

            # Validate hour/day BEFORE they reach root-owned systemd unit files.
            # Both are interpolated into OnCalendar=; reject anything that could
            # inject newlines or extra directives.
            try:
                hour_int = int(body.get("hour", 2))
            except (TypeError, ValueError):
                return _json(self, 400, {"error": "hour must be an integer 0-23"})
            if not 0 <= hour_int <= 23:
                return _json(self, 400, {"error": "hour must be between 0 and 23"})
            hour = f"{hour_int:02d}"

            VALID_DAYS = {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
            day = body.get("day", "Mon")
            if day not in VALID_DAYS:
                return _json(self, 400, {"error": f"day must be one of {sorted(VALID_DAYS)}"})

            if not freq:
                # Disable timer
                result = _run_schedule_cmd(["sudo", "systemctl", "disable", "--now", "talent-refresh.timer"])
                return _json(self, 200, result)

            cal_map = {
                "daily":   f"*-*-* {hour}:00:00",
                "weekly":  f"{day} *-*-* {hour}:00:00",
                "monthly": f"*-*-01 {hour}:00:00",
            }
            calendar = cal_map.get(freq)
            if not calendar:
                return _json(self, 400, {"error": f"Unknown freq: {freq}"})

            # Write the timer unit file and reload
            timer_unit = f"""[Unit]
Description=Talent Intelligence data refresh
After=network.target

[Timer]
OnCalendar={calendar}
Persistent=true

[Install]
WantedBy=timers.target
"""
            service_unit = f"""[Unit]
Description=Talent Intelligence data refresh job

[Service]
Type=oneshot
WorkingDirectory={ROOT}
ExecStart={VENV_PY} {SCRIPTS_DIR / 'run_batch.py'} --phases 1,2
ExecStartPost={VENV_PY} {SCRIPTS_DIR / 'refresh_reports.py'} --publish
"""
            try:
                Path("/etc/systemd/system/talent-refresh.timer").write_text(timer_unit)
                Path("/etc/systemd/system/talent-refresh.service").write_text(service_unit)
                subprocess.run(["sudo", "systemctl", "daemon-reload"], check=True, capture_output=True)
                subprocess.run(["sudo", "systemctl", "enable", "--now", "talent-refresh.timer"], check=True, capture_output=True)
                return _json(self, 200, {"applied": True, "OnCalendar": calendar})
            except Exception as exc:
                return _json(self, 500, {"error": str(exc)})

        return _json(self, 404, {"error": "Not found"})


def _run_schedule_cmd(cmd):
    try:
        subprocess.run(cmd, check=True, capture_output=True)
        return {"ok": True}
    except subprocess.CalledProcessError as e:
        return {"error": e.stderr.decode().strip() or str(e)}


# Entry point

def main():
    parser = argparse.ArgumentParser(description="Talent Intelligence admin API")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), AdminHandler)
    log.info("Admin server listening on http://%s:%d", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down")


if __name__ == "__main__":
    main()

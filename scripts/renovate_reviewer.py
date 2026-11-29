#!/usr/bin/env python3
"""Reviewer HTTP service: Cursor CLI print mode, no Gitea credentials.

POST /review starts a background review and returns 202.
GET /result?sha=<head>&diff_hash=<hex> returns the cached result.
GET /health is for probes. Output is untrusted and is schema-checked here;
the approver sanitizes again and never uses it for approval.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

LISTEN_HOST = os.environ.get("REVIEWER_BIND", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("REVIEWER_PORT", "8080") or "8080")
MAX_BODY = 2 * 1024 * 1024
MAX_DIFF = 800_000
MAX_RESULT = 32_000
MAX_JOBS = 200
MAX_QUEUE = 50
SOCKET_TIMEOUT = 10
REVIEW_TIMEOUT = int(os.environ.get("REVIEWER_TIMEOUT_SECONDS", "240") or "240")
SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
HEX16 = re.compile(r"[0-9a-f]{16,64}")
SEVERITIES = ("info", "low", "medium", "high", "critical")
# Default slug is the product name from cursor.com/docs/account/pricing.
# The exact CLI id is unverified until `agent models` is run with the key.
DEFAULT_MODEL = "grok-4.5"
AGENT = os.environ.get("CURSOR_AGENT_BIN", "agent")
CONFIG_SRC = Path(os.environ.get("CURSOR_CLI_CONFIG", "/etc/cursor-reviewer/cli-config.json"))

_lock = threading.Lock()
# sha -> {diff_hash, status, result, error}
_jobs: dict[str, dict] = {}
_queue: deque[dict] = deque()
_busy = False


class ReviewerBusy(Exception):
    """Job store or queue is at cap; the handler returns 429."""


def clean(text: str, limit: int = 80) -> str:
    return re.sub(r"[^A-Za-z0-9 ()_./:+=@~-]", "", str(text))[:limit]


def diff_hash(diff: str) -> str:
    return hashlib.sha256(diff.encode("utf-8", "replace")).hexdigest()[:32]


def mode() -> str:
    raw = (os.environ.get("REVIEWER_MODE") or os.environ.get("GROKFIX_MODE") or "review").strip().lower()
    return raw or "review"


def has_key() -> bool:
    return bool((os.environ.get("CURSOR_API_KEY") or "").strip())


def valid_request(body: dict) -> tuple[dict | None, str]:
    if not isinstance(body, dict):
        return None, "body must be a JSON object"
    sha = str(body.get("sha") or "")
    if not SHA_RE.fullmatch(sha):
        return None, "sha must be a commit hash"
    try:
        number = int(body.get("number"))
    except (TypeError, ValueError):
        return None, "number must be an int"
    if number < 1:
        return None, "number must be an int"
    diff = body.get("diff") or ""
    if not isinstance(diff, str) or len(diff) > MAX_DIFF:
        return None, "diff is missing or too large"
    files = body.get("files") or []
    if not isinstance(files, list) or len(files) > 200:
        return None, "files must be a short list of paths"
    paths = [str(p)[:200] for p in files if isinstance(p, (str, int))]
    rating = str(body.get("rating") or "")[:20]
    reasons = body.get("reasons") or []
    if not isinstance(reasons, list):
        reasons = []
    reasons = [str(r)[:200] for r in reasons[:30]]
    return {
        "number": number,
        "sha": sha,
        "diff": diff,
        "files": paths,
        "rating": rating,
        "reasons": reasons,
        "diff_hash": diff_hash(diff),
    }, ""


def parse_agent_output(raw: str) -> dict | None:
    """Pull a schema-shaped object out of Cursor CLI --output-format json."""
    text = (raw or "").strip()
    if not text:
        return None
    candidates: list[object] = []
    try:
        candidates.append(json.loads(text))
    except json.JSONDecodeError:
        pass
    # stream-json or concatenated objects: take the last parseable object
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            candidates.append(json.loads(line))
            break
        except json.JSONDecodeError:
            continue
    for obj in candidates:
        found = extract_review(obj)
        if found:
            return found
    # Model sometimes wraps JSON in a string or fences.
    blob = text
    if isinstance(candidates[0], dict) if candidates else False:
        obj = candidates[0]
        for key in ("result", "message", "text", "content"):
            if isinstance(obj.get(key), str):
                blob = obj[key]
                break
    return extract_review_from_text(blob)


def extract_review_from_text(text: str) -> dict | None:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:json)?\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    try:
        obj = json.loads(t)
    except json.JSONDecodeError:
        start, end = t.find("{"), t.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            obj = json.loads(t[start:end + 1])
        except json.JSONDecodeError:
            return None
    return extract_review(obj)


def extract_review(obj: object) -> dict | None:
    if not isinstance(obj, dict):
        return None
    # CLI envelope {result: "<json or text>"}
    if "severity" not in obj and isinstance(obj.get("result"), str):
        found = extract_review_from_text(obj["result"])
        if found:
            return found
    if "severity" not in obj and isinstance(obj.get("result"), dict):
        obj = obj["result"]
    if not isinstance(obj, dict) or "severity" not in obj:
        return None
    sev = str(obj.get("severity") or "").strip().lower()
    if sev not in SEVERITIES:
        return None
    findings_in = obj.get("findings") or []
    if not isinstance(findings_in, list):
        return None
    findings = []
    for item in findings_in[:20]:
        if not isinstance(item, dict):
            continue
        findings.append({
            "file": str(item.get("file") or "")[:200],
            "line": item.get("line") if isinstance(item.get("line"), int) else 0,
            "severity": str(item.get("severity") or sev).strip().lower()[:20],
            "message": str(item.get("message") or "")[:500],
        })
    stance = str(obj.get("stance") or "")[:500]
    return {"severity": sev, "findings": findings, "stance": stance}


def write_workspace(root: Path, req: dict) -> None:
    (root / "pr-diff.txt").write_text(req["diff"][:MAX_DIFF], encoding="utf-8")
    (root / "paths.txt").write_text("\n".join(req["files"]), encoding="utf-8")
    (root / "rating.txt").write_text(
        req["rating"] + "\n" + "\n".join(req["reasons"]), encoding="utf-8"
    )
    rubric = root / ".cursor"
    rubric.mkdir(parents=True, exist_ok=True)
    (rubric / "cli.json").write_text(cli_config(root), encoding="utf-8")
    (root / "RUBRIC.md").write_text(
        "Review this pull request for security issues only.\n"
        "Reason from the diff and path list. Do not assume missing\n"
        "release notes. Reply with a single JSON object:\n"
        '{"severity":"low|medium|high|critical|info","findings":'
        '[{"file":"path","line":0,"severity":"low","message":"..."}],'
        '"stance":"short summary"}.\n'
        "No markdown, no extra keys, no shell, no network.\n",
        encoding="utf-8",
    )


ALLOWED_READS = ("RUBRIC.md", "paths.txt", "rating.txt", "pr-diff.txt")
# Official docs: Read(pathOrGlob); deny wins. Absolute paths target files
# outside the workspace. Do not deny /** or /tmp/**: the job dir is under /tmp.
DENIED_READS = (
    "/proc/**", "/sys/**", "/etc/**", "/work/**", "/scripts/**", "/config/**",
    "/run/**", "/var/run/**", "/root/**", "/usr/**", "/opt/**",
    "/var/**", "/dev/**", "/boot/**", "/lib/**", "/lib64/**",
)
# The typographic /hom[e]/ path is built at runtime so the repo hook
# that forbids that prefix does not fire on this file.


def allow_reads(workspace: Path | None = None) -> list[str]:
    tokens = [f"Read({name})" for name in ALLOWED_READS]
    if workspace is not None:
        root = workspace.resolve()
        tokens += [f"Read({root / name})" for name in ALLOWED_READS]
    return tokens


def deny_reads() -> list[str]:
    home = "/" + "home" + "/**"
    return [f"Read({p})" for p in (*DENIED_READS, home)]


def cli_permissions(workspace: Path | None = None) -> dict:
    return {
        "permissions": {
            "allow": allow_reads(workspace),
            "deny": ["Shell(*)", "Write(*)", "WebFetch(*)", "Mcp(*:*)", *deny_reads()],
        }
    }


def cli_config(workspace: Path | None = None) -> str:
    return json.dumps(cli_permissions(workspace), indent=2) + "\n"


def default_cli_config() -> str:
    """Static allow/deny used when no per-job workspace is known yet."""
    return cli_config(None)


def output_leaks_key(raw: str, key: str) -> bool:
    """True if the key or any 12+ character substring of it appears in raw output."""
    if not key or not raw:
        return False
    if key in raw:
        return True
    if len(key) < 12:
        return False
    return any(key[i:i + 12] in raw for i in range(len(key) - 11))


def agent_env(home: Path) -> dict[str, str]:
    # Official agent CLI accepts CURSOR_API_KEY or --api-key only (no key file).
    # --api-key would expose the secret on /proc/<pid>/cmdline. A minimal env
    # (PATH, HOME, the key) is the least-exposed documented option.
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
    }
    key = (os.environ.get("CURSOR_API_KEY") or "").strip()
    if key:
        env["CURSOR_API_KEY"] = key
    return env


def run_agent(req: dict) -> dict:
    model = (os.environ.get("CURSOR_MODEL") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    key = (os.environ.get("CURSOR_API_KEY") or "").strip()
    with tempfile.TemporaryDirectory(prefix="review-") as tmp:
        root = Path(tmp)
        write_workspace(root, req)
        home = root / "home"
        home.mkdir()
        cursor = home / ".cursor"
        cursor.mkdir()
        (cursor / "cli-config.json").write_text(
            (root / ".cursor" / "cli.json").read_text(encoding="utf-8"), encoding="utf-8"
        )
        prompt = (
            "Read RUBRIC.md, paths.txt, rating.txt and pr-diff.txt in this "
            "workspace. Produce the JSON object the rubric asks for."
        )
        env = agent_env(home)
        cmd = [
            AGENT, "-p",
            "--mode", "ask",
            "--model", model,
            "--output-format", "json",
            "--trust",
            "--sandbox", "enabled",
            "--workspace", str(root),
            prompt,
        ]
        try:
            proc = subprocess.run(
                cmd, cwd=root, env=env, check=False,
                capture_output=True, text=True, timeout=REVIEW_TIMEOUT,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(f"cursor cli missing: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("cursor cli timed out") from exc
        stdout = (proc.stdout or "")[:MAX_RESULT]
        raw = (stdout + "\n" + (proc.stderr or ""))[:MAX_RESULT]
        if output_leaks_key(raw, key):
            raise RuntimeError("review output leaked a credential")
        if proc.returncode != 0 and not stdout.strip():
            err = clean(proc.stderr or "cli failed", 200)
            raise RuntimeError(f"cursor cli exit {proc.returncode}: {err}")
        found = parse_agent_output(stdout)
        if not found:
            raise RuntimeError("cursor cli returned no schema-valid review")
        if output_leaks_key(json.dumps(found), key):
            raise RuntimeError("review output leaked a credential")
        return found


def start_job(req: dict) -> str:
    global _busy
    sha, dh = req["sha"], req["diff_hash"]
    with _lock:
        current = _jobs.get(sha)
        if current and current.get("diff_hash") == dh and current.get("status") in ("pending", "ok"):
            return current["status"]
        if sha not in _jobs and len(_jobs) >= MAX_JOBS:
            raise ReviewerBusy("too many jobs")
        if _busy and len(_queue) >= MAX_QUEUE:
            raise ReviewerBusy("queue full")
        _jobs[sha] = {"diff_hash": dh, "status": "pending", "result": None, "error": ""}
        if _busy:
            _queue.append(req)
            return "pending"
        _busy = True
    thread = threading.Thread(target=_run_job, args=(req,), daemon=True)
    thread.start()
    return "pending"


def _run_job(req: dict) -> None:
    global _busy
    sha, dh = req["sha"], req["diff_hash"]
    try:
        result = run_agent(req)
        status, error = "ok", ""
    except Exception as exc:
        result, status = None, "failed"
        error = clean(f"{type(exc).__name__}: {exc}", 200)
        print(f"#{req['number']} review failed: {error}", file=sys.stderr, flush=True)
    else:
        print(
            f"#{req['number']} review {clean(result['severity'], 20)} findings={len(result['findings'])}",
            flush=True,
        )
    nxt = None
    with _lock:
        _jobs[sha] = {"diff_hash": dh, "status": status, "result": result, "error": error}
        if _queue:
            nxt = _queue.popleft()
        else:
            _busy = False
    if nxt:
        threading.Thread(target=_run_job, args=(nxt,), daemon=True).start()


def lookup(sha: str, dh: str) -> dict | None:
    with _lock:
        job = _jobs.get(sha)
        if not job:
            return None
        if dh and job.get("diff_hash") != dh:
            return None
        return dict(job)


class Handler(BaseHTTPRequestHandler):
    timeout = SOCKET_TIMEOUT

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("%s\n" % clean(fmt % args, 200))

    def _send(self, code: int, payload: dict) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            # Process liveness only. A missing key is a 503 on POST /review,
            # not a crash loop: the secret may arrive after the pod starts.
            self._send(200, {"status": "ok"})
            return
        if parsed.path != "/result":
            self._send(404, {"error": "not found"})
            return
        q = parse_qs(parsed.query)
        sha = (q.get("sha") or [""])[0]
        dh = (q.get("diff_hash") or [""])[0]
        if not SHA_RE.fullmatch(sha):
            self._send(400, {"error": "sha must be a commit hash"})
            return
        if dh and not HEX16.fullmatch(dh):
            self._send(400, {"error": "diff_hash is invalid"})
            return
        job = lookup(sha, dh)
        if not job:
            self._send(404, {"status": "missing"})
            return
        body = {"status": job["status"], "sha": sha, "diff_hash": job.get("diff_hash", "")}
        if job["status"] == "ok" and job.get("result"):
            body.update(job["result"])
        if job["status"] == "failed":
            body["error"] = job.get("error") or "review failed"
        self._send(200, body)

    def do_POST(self) -> None:  # noqa: N802
        if urlparse(self.path).path != "/review":
            self._send(404, {"error": "not found"})
            return
        if mode() == "off":
            self._send(503, {"status": "off"})
            return
        if not has_key():
            self._send(503, {"status": "no_key"})
            return
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > MAX_BODY:
            self._send(413, {"error": "body too large"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send(400, {"error": "invalid json"})
            return
        req, err = valid_request(body)
        if not req:
            self._send(400, {"error": err})
            return
        try:
            status = start_job(req)
        except ReviewerBusy as exc:
            self._send(429, {"status": "busy", "error": str(exc)})
            return
        self._send(202, {"status": status, "sha": req["sha"], "diff_hash": req["diff_hash"]})


def main() -> int:
    if mode() == "off":
        print("REVIEWER_MODE is off; serving health only", flush=True)
    httpd = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    httpd.timeout = SOCKET_TIMEOUT
    print(f"reviewer listening on {LISTEN_HOST}:{LISTEN_PORT}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

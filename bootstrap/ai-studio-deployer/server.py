#!/usr/bin/env python3
"""
On-VM AI Studio Repo Switcher & Builder for Oracle VM (k3s).

Runs on the Oracle VM host (bound to private node IP, exposed only via Caddy at
https://deploy.ntnu.duckdns.org). Polls the targeted GitHub repo/branch for new
commits, builds an arm64 container image locally on the Oracle VM using a
resilient Node 22 universal Dockerfile (or the repo's own Dockerfile), imports
the image into k3s containerd, rolls out deploy/ntnu-campus-firebase with
automatic rollback on failure, and serves a token-protected Web UI + JSON API.
"""

from __future__ import annotations

import hashlib
import hmac
import http.cookies
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BIND_HOST = os.environ.get("BIND_HOST", "10.20.1.122")
BIND_PORT = int(os.environ.get("BIND_PORT", "18888"))
DEPLOY_TOKEN = os.environ.get("DEPLOY_TOKEN", "").strip()
STATE_DIR = Path(os.environ.get("STATE_DIR", "/var/lib/ai-studio-deployer"))
STATE_FILE = STATE_DIR / "state.json"
BUILDS_DIR = STATE_DIR / "builds"
GIT_KEY_FILE = os.environ.get("GIT_KEY_FILE", "/etc/oracle-vm/ai-studio-git-key")
KNOWN_HOSTS_FILE = os.environ.get("KNOWN_HOSTS_FILE", "/etc/oracle-vm/github-known-hosts")
K8S_NAMESPACE = os.environ.get("K8S_NAMESPACE", "ntnu-campus-firebase")
K8S_DEPLOYMENT = os.environ.get("K8S_DEPLOYMENT", "ntnu-campus-firebase")
K8S_CONTAINER = os.environ.get("K8S_CONTAINER", "ntnu-campus-firebase")
IMAGE_REPO = os.environ.get("IMAGE_REPO", "docker.io/local/ntnu-campus-firebase")
LIVE_URL = os.environ.get("LIVE_URL", "https://ntnu.duckdns.org")
DEFAULT_REPO = os.environ.get("DEFAULT_REPO", "https://github.com/givilamer2/NTNU-Campus")
DEFAULT_BRANCH = os.environ.get("DEFAULT_BRANCH", "main")
DEFAULT_POLL_SEC = int(os.environ.get("DEFAULT_POLL_SEC", "45"))
COOKIE_NAME = "ai_studio_deploy_session"

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/\-]{1,128}$")

STATIC_SERVER_MJS = r"""import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';

const rootDir = path.resolve(process.argv[2] || '/app/dist');
const port = Number(process.env.PORT) || 3000;
const host = process.env.HOST || '0.0.0.0';

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.mjs': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.webmanifest': 'application/manifest+json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
  '.gif': 'image/gif',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
  '.wasm': 'application/wasm',
  '.mp3': 'audio/mpeg',
  '.wav': 'audio/wav',
  '.ogg': 'audio/ogg',
  '.mp4': 'video/mp4',
  '.glb': 'model/gltf-binary',
  '.gltf': 'model/gltf+json',
  '.txt': 'text/plain; charset=utf-8',
};

function sendFile(res, filePath) {
  const ext = path.extname(filePath).toLowerCase();
  const contentType = MIME[ext] || 'application/octet-stream';
  const cache = ext === '.html' || path.basename(filePath) === 'sw.js'
    ? 'no-cache'
    : 'public, max-age=31536000, immutable';
  res.writeHead(200, { 'Content-Type': contentType, 'Cache-Control': cache });
  fs.createReadStream(filePath).pipe(res);
}

const server = http.createServer((req, res) => {
  const urlPath = decodeURIComponent((req.url || '/').split('?')[0]);
  if (urlPath === '/healthz' || urlPath === '/api/health') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ ok: true, mode: 'static', root: rootDir }));
    return;
  }
  const safePath = path.normalize(urlPath).replace(/^(\.\.[/\\])+/, '');
  let candidate = path.join(rootDir, safePath);
  if (!candidate.startsWith(rootDir)) {
    res.writeHead(403);
    res.end('Forbidden');
    return;
  }
  if (fs.existsSync(candidate) && fs.statSync(candidate).isDirectory()) {
    candidate = path.join(candidate, 'index.html');
  }
  if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
    sendFile(res, candidate);
    return;
  }
  const fallback = path.join(rootDir, 'index.html');
  if (fs.existsSync(fallback)) {
    sendFile(res, fallback);
    return;
  }
  res.writeHead(404, { 'Content-Type': 'text/plain' });
  res.end('Not found');
});

server.listen(port, host, () => {
  console.log(`Static SPA server listening on http://${host}:${port} (root: ${rootDir})`);
});
"""

ENTRYPOINT_SH = r"""#!/bin/sh
set -eu

export NODE_ENV="${NODE_ENV:-production}"
export PORT="${PORT:-3000}"
export HOST="${HOST:-0.0.0.0}"

has_script() {
  [ -f package.json ] && node -e "const p=require('./package.json'); process.exit(p.scripts && p.scripts[process.argv[1]] ? 0 : 1)" "$1"
}

if has_script start; then
  echo "[entrypoint] Starting via: npm run start"
  exec npm run start
elif [ -f server.ts ]; then
  echo "[entrypoint] Starting via: npx tsx server.ts"
  exec npx --no-install tsx server.ts
elif [ -f server.mjs ]; then
  echo "[entrypoint] Starting via: node server.mjs"
  exec node server.mjs
elif [ -f server.js ]; then
  echo "[entrypoint] Starting via: node server.js"
  exec node server.js
elif [ -f dist/index.html ]; then
  echo "[entrypoint] Serving static build: /app/dist"
  exec node /usr/local/bin/ai-studio-static-server.mjs /app/dist
elif [ -f build/index.html ]; then
  echo "[entrypoint] Serving static build: /app/build"
  exec node /usr/local/bin/ai-studio-static-server.mjs /app/build
elif [ -f index.html ]; then
  echo "[entrypoint] Serving static root: /app"
  exec node /usr/local/bin/ai-studio-static-server.mjs /app
elif has_script preview; then
  echo "[entrypoint] Starting via: npm run preview -- --host 0.0.0.0 --port ${PORT}"
  exec npm run preview -- --host 0.0.0.0 --port "${PORT}"
else
  echo "[entrypoint] ERROR: Could not determine how to start this repository." >&2
  ls -la >&2
  exit 1
fi
"""

UNIVERSAL_DOCKERFILE = r"""FROM node:22-slim

WORKDIR /app
ENV NODE_ENV=production
ENV PORT=3000
ENV HOST=0.0.0.0
ENV HOME=/home/node

COPY .ai-studio-static-server.mjs /usr/local/bin/ai-studio-static-server.mjs
COPY .ai-studio-entrypoint.sh /usr/local/bin/ai-studio-entrypoint.sh
RUN chmod +x /usr/local/bin/ai-studio-entrypoint.sh

COPY . .
RUN rm -f .ai-studio-static-server.mjs .ai-studio-entrypoint.sh .ai-studio-Dockerfile

RUN if [ -f package.json ]; then \
      echo "[build] Installing dependencies with npm..." && \
      NODE_ENV=development npm install --no-audit --no-fund --legacy-peer-deps && \
      if node -e "const p=require('./package.json'); process.exit(p.scripts && p.scripts.build ? 0 : 1)"; then \
        echo "[build] Running npm run build..." && \
        NODE_ENV=production npm run build; \
      else \
        echo "[build] No build script in package.json; skipping build."; \
      fi && \
      npm cache clean --force; \
    else \
      echo "[build] No package.json found; static site mode."; \
    fi && \
    chown -R 1000:1000 /app /home/node

USER 1000:1000
EXPOSE 3000
ENTRYPOINT ["/usr/local/bin/ai-studio-entrypoint.sh"]
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_repo_url(raw: str) -> tuple[str, str]:
    """Return (https_url, owner/repo) for GitHub URLs or short owner/repo."""
    s = raw.strip()
    if not s:
        raise ValueError("Repository URL cannot be empty.")

    # Handle owner/repo shorthand
    if REPO_RE.match(s):
        slug = s[:-4] if s.endswith(".git") else s
        return f"https://github.com/{slug}", slug

    # Handle git@github.com:owner/repo(.git)
    m = re.match(r"^git@github\.com:([^/]+/[^/]+?)(?:\.git)?/?$", s)
    if m and REPO_RE.match(m.group(1)):
        slug = m.group(1)
        return f"https://github.com/{slug}", slug

    # Handle https://github.com/owner/repo(.git|/tree/...)
    parsed = urllib.parse.urlparse(s)
    if parsed.scheme in ("http", "https") and parsed.netloc.lower() in ("github.com", "www.github.com"):
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2:
            owner = parts[0]
            repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
            slug = f"{owner}/{repo}"
            if REPO_RE.match(slug):
                return f"https://github.com/{slug}", slug

    raise ValueError("Enter a valid GitHub repository URL (e.g. https://github.com/owner/repo or owner/repo).")


def normalize_branch(raw: str | None) -> str:
    b = (raw or "main").strip()
    if not b:
        return "main"
    if not BRANCH_RE.match(b) or ".." in b or b.startswith("/") or b.endswith("/"):
        raise ValueError("Invalid branch name.")
    return b


def git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if Path(GIT_KEY_FILE).is_file():
        ssh_cmd = f"ssh -i {GIT_KEY_FILE} -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15"
        if Path(KNOWN_HOSTS_FILE).is_file():
            ssh_cmd += f" -o UserKnownHostsFile={KNOWN_HOSTS_FILE} -o StrictHostKeyChecking=yes"
        else:
            ssh_cmd += " -o StrictHostKeyChecking=accept-new"
        env["GIT_SSH_COMMAND"] = ssh_cmd
    return env


def git_clone_url(https_url: str, slug: str) -> str:
    if Path(GIT_KEY_FILE).is_file():
        return f"git@github.com:{slug}.git"
    return f"{https_url}.git"


class DeployerState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        BUILDS_DIR.mkdir(parents=True, exist_ok=True)
        self.data = self._load()
        self.active_build: dict[str, Any] | None = None
        self.active_log_lines: list[str] = []
        self.queued_request: dict[str, Any] | None = None
        self.build_event = threading.Event()
        self.poll_event = threading.Event()
        self.last_poll_at: str | None = None
        self.last_poll_sha: str | None = None
        self.last_poll_error: str | None = None

    def _default_state(self) -> dict[str, Any]:
        https_url, slug = normalize_repo_url(DEFAULT_REPO)
        return {
            "repoUrl": https_url,
            "slug": slug,
            "branch": DEFAULT_BRANCH,
            "autoDeploy": True,
            "pollIntervalSec": DEFAULT_POLL_SEC,
            "ignoreRepoDockerfile": False,
            "presets": [
                {"label": slug.split("/")[-1], "repoUrl": https_url, "slug": slug, "branch": DEFAULT_BRANCH},
            ],
            "current": None,
            "lastFailedKey": None,
            "history": [],
        }

    def _load(self) -> dict[str, Any]:
        if STATE_FILE.is_file():
            try:
                data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                defaults = self._default_state()
                for k, v in defaults.items():
                    data.setdefault(k, v)
                return data
            except Exception:
                pass
        data = self._default_state()
        self._save_unlocked(data)
        return data

    def _save_unlocked(self, data: dict[str, Any] | None = None) -> None:
        payload = data if data is not None else self.data
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(STATE_FILE)

    def save(self) -> None:
        with self.lock:
            self._save_unlocked()

    def ensure_preset(self, https_url: str, slug: str, branch: str, label: str | None = None) -> None:
        with self.lock:
            presets = self.data.setdefault("presets", [])
            for p in presets:
                if p.get("slug", "").lower() == slug.lower() and p.get("branch") == branch:
                    if label:
                        p["label"] = label
                    self._save_unlocked()
                    return
            presets.insert(0, {
                "label": label or slug.split("/")[-1],
                "repoUrl": https_url,
                "slug": slug,
                "branch": branch,
            })
            self.data["presets"] = presets[:20]
            self._save_unlocked()

    def remove_preset(self, slug: str, branch: str) -> None:
        with self.lock:
            self.data["presets"] = [
                p for p in self.data.get("presets", [])
                if not (p.get("slug", "").lower() == slug.lower() and p.get("branch") == branch)
            ]
            self._save_unlocked()

    def enqueue_build(
        self,
        repo_url: str | None = None,
        branch: str | None = None,
        trigger: str = "manual",
        ignore_repo_dockerfile: bool | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            if repo_url is not None:
                https_url, slug = normalize_repo_url(repo_url)
                br = normalize_branch(branch if branch is not None else self.data["branch"])
                self.data["repoUrl"] = https_url
                self.data["slug"] = slug
                self.data["branch"] = br
                self.data["lastFailedKey"] = None
                self.ensure_preset(https_url, slug, br)
            else:
                https_url = self.data["repoUrl"]
                slug = self.data["slug"]
                br = normalize_branch(branch if branch is not None else self.data["branch"])
                self.data["branch"] = br
                self.data["lastFailedKey"] = None

            if ignore_repo_dockerfile is not None:
                self.data["ignoreRepoDockerfile"] = bool(ignore_repo_dockerfile)
            self._save_unlocked()

            req = {
                "repoUrl": https_url,
                "slug": slug,
                "branch": br,
                "trigger": trigger,
                "ignoreRepoDockerfile": bool(self.data.get("ignoreRepoDockerfile", False)),
                "requestedAt": utc_now(),
            }
            self.queued_request = req
            self.build_event.set()
            return req

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            pod_status = get_pod_summary()
            return {
                "liveUrl": LIVE_URL,
                "target": {
                    "repoUrl": self.data["repoUrl"],
                    "slug": self.data["slug"],
                    "branch": self.data["branch"],
                    "autoDeploy": bool(self.data.get("autoDeploy", True)),
                    "pollIntervalSec": int(self.data.get("pollIntervalSec", DEFAULT_POLL_SEC)),
                    "ignoreRepoDockerfile": bool(self.data.get("ignoreRepoDockerfile", False)),
                },
                "current": self.data.get("current"),
                "presets": self.data.get("presets", []),
                "activeBuild": self.active_build,
                "queued": self.queued_request is not None,
                "poll": {
                    "lastPollAt": self.last_poll_at,
                    "lastPollSha": self.last_poll_sha,
                    "lastPollError": self.last_poll_error,
                },
                "pod": pod_status,
                "history": self.data.get("history", [])[:15],
            }


def get_pod_summary() -> dict[str, Any]:
    try:
        out = subprocess.check_output(
            [
                "k3s", "kubectl", "-n", K8S_NAMESPACE, "get", "pods",
                "-l", f"app.kubernetes.io/name={K8S_DEPLOYMENT}",
                "-o", "json",
            ],
            stderr=subprocess.DEVNULL,
            timeout=5,
            text=True,
        )
        items = json.loads(out).get("items", [])
        if not items:
            return {"phase": "Missing", "ready": False, "restarts": 0, "image": ""}
        # Pick newest pod
        items.sort(key=lambda p: p.get("metadata", {}).get("creationTimestamp", ""), reverse=True)
        pod = items[0]
        statuses = pod.get("status", {}).get("containerStatuses", [])
        ready = bool(statuses and statuses[0].get("ready"))
        restarts = statuses[0].get("restartCount", 0) if statuses else 0
        image = statuses[0].get("image", "") if statuses else ""
        return {
            "name": pod.get("metadata", {}).get("name", ""),
            "phase": pod.get("status", {}).get("phase", "Unknown"),
            "ready": ready,
            "restarts": restarts,
            "image": image,
        }
    except Exception as exc:
        return {"phase": "Unknown", "ready": False, "restarts": 0, "error": str(exc)}


def ls_remote_head(https_url: str, slug: str, branch: str) -> str:
    url = git_clone_url(https_url, slug)
    res = subprocess.run(
        ["git", "ls-remote", url, f"refs/heads/{branch}"],
        env=git_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "git ls-remote failed").strip()
        raise RuntimeError(err)
    line = res.stdout.strip().splitlines()[0] if res.stdout.strip() else ""
    if not line:
        raise RuntimeError(f"Branch '{branch}' not found in {slug}.")
    return line.split()[0]


class BuildRunner:
    def __init__(self, state: DeployerState) -> None:
        self.state = state

    def start(self) -> None:
        threading.Thread(target=self._build_loop, name="build-worker", daemon=True).start()
        threading.Thread(target=self._poll_loop, name="git-poller", daemon=True).start()

    def _poll_loop(self) -> None:
        # Give server a couple seconds to finish booting
        time.sleep(3)
        while True:
            with self.state.lock:
                auto = bool(self.state.data.get("autoDeploy", True))
                interval = max(15, min(600, int(self.state.data.get("pollIntervalSec", DEFAULT_POLL_SEC))))
                https_url = self.state.data["repoUrl"]
                slug = self.state.data["slug"]
                branch = self.state.data["branch"]
                current = self.state.data.get("current") or {}
                last_failed_key = self.state.data.get("lastFailedKey")
                busy = self.state.active_build is not None or self.state.queued_request is not None

            if auto and not busy:
                try:
                    sha = ls_remote_head(https_url, slug, branch)
                    with self.state.lock:
                        self.state.last_poll_at = utc_now()
                        self.state.last_poll_sha = sha
                        self.state.last_poll_error = None
                        cur_match = (
                            current.get("slug", "").lower() == slug.lower()
                            and current.get("branch") == branch
                            and current.get("sha") == sha
                        )
                        fail_key = f"{slug.lower()}@{branch}@{sha}"
                        if not cur_match and last_failed_key != fail_key:
                            self.state.enqueue_build(trigger="auto-poll")
                except Exception as exc:
                    with self.state.lock:
                        self.state.last_poll_at = utc_now()
                        self.state.last_poll_error = str(exc)[:300]

            self.state.poll_event.wait(timeout=interval)
            self.state.poll_event.clear()

    def _build_loop(self) -> None:
        while True:
            self.state.build_event.wait()
            while True:
                with self.state.lock:
                    req = self.state.queued_request
                    self.state.queued_request = None
                    if req is None:
                        self.state.build_event.clear()
                        break
                self._execute_build(req)

    def _execute_build(self, req: dict[str, Any]) -> None:
        build_id = f"{int(time.time())}-{secrets.token_hex(3)}"
        log_path = BUILDS_DIR / f"{build_id}.log"
        started_ts = time.time()
        started_at = utc_now()

        build_info: dict[str, Any] = {
            "id": build_id,
            "repoUrl": req["repoUrl"],
            "slug": req["slug"],
            "branch": req["branch"],
            "trigger": req["trigger"],
            "status": "building",
            "startedAt": started_at,
            "finishedAt": None,
            "durationSec": None,
            "sha": None,
            "shortSha": None,
            "commitMessage": None,
            "image": None,
            "error": None,
        }

        with self.state.lock:
            self.state.active_build = build_info
            self.state.active_log_lines = []

        log_fh = log_path.open("w", encoding="utf-8")

        def log(msg: str) -> None:
            line = f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {msg}"
            log_fh.write(line + "\n")
            log_fh.flush()
            with self.state.lock:
                self.state.active_log_lines.append(line)
                if len(self.state.active_log_lines) > 2000:
                    self.state.active_log_lines = self.state.active_log_lines[-2000:]

        def run_stream(cmd: list[str], env: dict[str, str] | None = None, cwd: str | None = None) -> None:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
                cwd=cwd,
                bufsize=1,
            )
            assert proc.stdout is not None
            for raw in proc.stdout:
                log(raw.rstrip("\r\n"))
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(f"Command failed (exit {rc}): {' '.join(cmd)}")

        tmp_dir = tempfile.mkdtemp(prefix=f"ai-studio-build-{build_id}-")
        image_ref: str | None = None
        docker_started = False
        try:
            clone_url = git_clone_url(req["repoUrl"], req["slug"])
            log(f"=== Build {build_id} ({req['trigger']}) ===")
            log(f"Target: {req['repoUrl']} (branch: {req['branch']})")
            log(f"Cloning {clone_url} on Oracle VM ({os.uname().machine})...")
            run_stream(
                ["git", "clone", "--depth", "1", "--branch", req["branch"], clone_url, tmp_dir],
                env=git_env(),
            )

            sha = subprocess.check_output(["git", "-C", tmp_dir, "rev-parse", "HEAD"], text=True).strip()
            short_sha = sha[:8]
            commit_msg = subprocess.check_output(["git", "-C", tmp_dir, "log", "-1", "--format=%s"], text=True).strip()[:140]
            with self.state.lock:
                build_info["sha"] = sha
                build_info["shortSha"] = short_sha
                build_info["commitMessage"] = commit_msg
            log(f"Checked out commit {short_sha}: {commit_msg}")

            # Remove .git to keep build context clean
            shutil.rmtree(Path(tmp_dir) / ".git", ignore_errors=True)
            shutil.rmtree(Path(tmp_dir) / "node_modules", ignore_errors=True)

            repo_dockerfile = Path(tmp_dir) / "Dockerfile"
            use_repo_dockerfile = repo_dockerfile.is_file() and not req.get("ignoreRepoDockerfile", False)
            if use_repo_dockerfile:
                dockerfile_arg = str(repo_dockerfile)
                log("Detected repo Dockerfile — building with repo's Dockerfile.")
            else:
                (Path(tmp_dir) / ".ai-studio-static-server.mjs").write_text(STATIC_SERVER_MJS, encoding="utf-8")
                (Path(tmp_dir) / ".ai-studio-entrypoint.sh").write_text(ENTRYPOINT_SH, encoding="utf-8")
                gen_df = Path(tmp_dir) / ".ai-studio-Dockerfile"
                gen_df.write_text(UNIVERSAL_DOCKERFILE, encoding="utf-8")
                dockerfile_arg = str(gen_df)
                log("Using universal AI Studio Node 22 Dockerfile.")

            tag = f"{short_sha}-{int(started_ts)}"
            image_ref = f"{IMAGE_REPO}:{tag}"
            k8s_image = image_ref.removeprefix("docker.io/")
            with self.state.lock:
                build_info["image"] = k8s_image

            log("Starting Docker daemon on Oracle VM for arm64 build...")
            run_stream(["systemctl", "start", "docker.service"])
            docker_started = True

            log(f"Building image {image_ref}...")
            run_stream(["docker", "build", "-f", dockerfile_arg, "-t", image_ref, tmp_dir])

            log(f"Importing {image_ref} into k3s containerd...")
            save_proc = subprocess.Popen(["docker", "save", image_ref], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            imp_proc = subprocess.Popen(
                ["k3s", "ctr", "images", "import", "-"],
                stdin=save_proc.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            assert save_proc.stdout is not None
            save_proc.stdout.close()
            assert imp_proc.stdout is not None
            for line in imp_proc.stdout:
                log(line.rstrip("\r\n"))
            imp_rc = imp_proc.wait()
            save_stderr = save_proc.stderr.read().decode("utf-8", errors="replace") if save_proc.stderr else ""
            save_rc = save_proc.wait()
            if save_rc != 0 or imp_rc != 0:
                raise RuntimeError(f"Image import failed (save={save_rc}, import={imp_rc}): {save_stderr}")

            log("Updating Kubernetes Deployment image & annotations...")
            run_stream([
                "k3s", "kubectl", "-n", K8S_NAMESPACE, "set", "image",
                f"deploy/{K8S_DEPLOYMENT}", f"{K8S_CONTAINER}={k8s_image}",
            ])
            patch_body = json.dumps({
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {
                                "ai-studio/repo": req["repoUrl"],
                                "ai-studio/branch": req["branch"],
                                "ai-studio/sha": sha,
                                "ai-studio/build-id": build_id,
                                "ai-studio/built-at": utc_now(),
                            }
                        }
                    }
                }
            })
            run_stream([
                "k3s", "kubectl", "-n", K8S_NAMESPACE, "patch", "deploy", K8S_DEPLOYMENT,
                "--type", "merge", "-p", patch_body,
            ])

            log("Waiting for rollout to become Ready (timeout 90s)...")
            try:
                run_stream([
                    "k3s", "kubectl", "-n", K8S_NAMESPACE, "rollout", "status",
                    f"deploy/{K8S_DEPLOYMENT}", "--timeout=90s",
                ])
            except Exception as rollout_exc:
                log(f"Rollout failed: {rollout_exc}")
                log("Capturing failing pod logs before automatic rollback...")
                pod_logs = subprocess.run(
                    [
                        "k3s", "kubectl", "-n", K8S_NAMESPACE, "logs",
                        "-l", f"app.kubernetes.io/name={K8S_DEPLOYMENT}",
                        "--tail=60", "--all-containers=true",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                for l in (pod_logs.stdout or pod_logs.stderr or "").splitlines():
                    log(f"[pod] {l}")
                log("Rolling back Deployment to previous healthy revision...")
                subprocess.run(
                    ["k3s", "kubectl", "-n", K8S_NAMESPACE, "rollout", "undo", f"deploy/{K8S_DEPLOYMENT}"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                raise RuntimeError("New container failed readiness check; automatically rolled back to previous version.") from rollout_exc

            log("Pruning old local images in k3s containerd (keeping latest 2)...")
            self._prune_k3s_images(keep=2, log=log)

            finished_at = utc_now()
            duration = round(time.time() - started_ts, 1)
            build_info["status"] = "succeeded"
            build_info["finishedAt"] = finished_at
            build_info["durationSec"] = duration
            log(f"=== Deploy succeeded in {duration}s → {LIVE_URL} ===")

            with self.state.lock:
                self.state.data["current"] = {
                    "repoUrl": req["repoUrl"],
                    "slug": req["slug"],
                    "branch": req["branch"],
                    "sha": sha,
                    "shortSha": short_sha,
                    "commitMessage": commit_msg,
                    "image": k8s_image,
                    "buildId": build_id,
                    "deployedAt": finished_at,
                }
                self.state.data["lastFailedKey"] = None
                self.state.data["history"] = [build_info] + self.state.data.get("history", [])[:14]
                self.state.save()
        except Exception as exc:
            finished_at = utc_now()
            duration = round(time.time() - started_ts, 1)
            build_info["status"] = "failed"
            build_info["finishedAt"] = finished_at
            build_info["durationSec"] = duration
            build_info["error"] = str(exc)[:400]
            log(f"ERROR: {exc}")
            with self.state.lock:
                if build_info.get("sha"):
                    self.state.data["lastFailedKey"] = f"{req['slug'].lower()}@{req['branch']}@{build_info['sha']}"
                self.state.data["history"] = [build_info] + self.state.data.get("history", [])[:14]
                self.state.save()
        finally:
            try:
                if docker_started:
                    if image_ref:
                        subprocess.run(["docker", "rmi", image_ref], capture_output=True, timeout=30)
                    subprocess.run(
                        ["docker", "builder", "prune", "-f", "--keep-storage=4GB"],
                        capture_output=True,
                        timeout=60,
                    )
                    with self.state.lock:
                        has_more = self.state.queued_request is not None
                    if not has_more:
                        subprocess.run(
                            ["systemctl", "stop", "docker.service", "docker.socket"],
                            capture_output=True,
                            timeout=30,
                        )
            except Exception as cleanup_exc:
                log(f"Cleanup warning: {cleanup_exc}")
            shutil.rmtree(tmp_dir, ignore_errors=True)
            log_fh.close()
            # Prune old build log files (keep newest 25)
            logs = sorted(BUILDS_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in logs[25:]:
                old.unlink(missing_ok=True)
            with self.state.lock:
                self.state.active_build = None

    def _prune_k3s_images(self, keep: int, log) -> None:
        try:
            out = subprocess.check_output(["k3s", "ctr", "images", "ls", "-q"], text=True, timeout=15)
            prefix = f"{IMAGE_REPO}:"
            tags = [line.strip() for line in out.splitlines() if line.strip().startswith(prefix)]
            # Sort descending by timestamp suffix (or lexicographically)
            def sort_key(ref: str) -> tuple[int, str]:
                suffix = ref.rsplit("-", 1)[-1]
                return (int(suffix) if suffix.isdigit() else 0, ref)
            tags.sort(key=sort_key, reverse=True)
            for stale in tags[keep:]:
                subprocess.run(["k3s", "ctr", "images", "rm", stale], capture_output=True, timeout=30)
                log(f"Removed old image: {stale}")
        except Exception as exc:
            log(f"Image prune warning: {exc}")


HTML_UI = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>AI Studio Deploy Switcher — ntnu.duckdns.org</title>
<style>
  :root {
    --bg: #0b1020;
    --surface: #131a2e;
    --surface-2: #1a233d;
    --border: #263254;
    --text: #e6ecf8;
    --muted: #8f9db8;
    --accent: #38bdf8;
    --accent-2: #0ea5e9;
    --ok: #22c55e;
    --warn: #f59e0b;
    --err: #ef4444;
    --radius: 12px;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: radial-gradient(circle at top right, #162246 0%, var(--bg) 55%);
    color: var(--text);
    min-height: 100vh;
  }
  .wrap { max-width: 960px; margin: 0 auto; padding: 24px 16px 48px; }
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; margin-bottom: 20px;
  }
  h1 { font-size: 1.35rem; margin: 0; letter-spacing: -0.02em; }
  .sub { color: var(--muted); font-size: 0.9rem; margin-top: 2px; }
  .live-link {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 8px 14px; border-radius: 999px;
    background: rgba(56, 189, 248, 0.14); border: 1px solid rgba(56, 189, 248, 0.4);
    color: #bae6fd; text-decoration: none; font-weight: 600; font-size: 0.9rem;
  }
  .live-link:hover { background: rgba(56, 189, 248, 0.24); }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--ok); display: inline-block; }
  .dot.warn { background: var(--warn); }
  .dot.err { background: var(--err); }
  .card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 18px; margin-bottom: 16px;
  }
  .card h2 {
    margin: 0 0 12px; font-size: 1rem; color: #cbd5e1;
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; }
  .stat { background: var(--surface-2); padding: 12px; border-radius: 10px; border: 1px solid var(--border); }
  .stat .k { font-size: 0.75rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
  .stat .v { font-size: 0.95rem; margin-top: 4px; word-break: break-word; font-weight: 600; }
  .stat .v a { color: var(--accent); text-decoration: none; }
  .stat .v a:hover { text-decoration: underline; }
  .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  input[type="text"], input[type="password"], input[type="number"] {
    background: #0d1326; color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 10px 12px; font-size: 0.95rem; outline: none;
  }
  input:focus { border-color: var(--accent); }
  .grow { flex: 1 1 320px; }
  .branch { width: 130px; }
  button {
    border: 0; border-radius: 8px; padding: 10px 16px; font-weight: 600; font-size: 0.9rem;
    cursor: pointer; transition: opacity 0.15s, background 0.15s;
  }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn-primary { background: var(--accent-2); color: #fff; }
  .btn-primary:hover:not(:disabled) { background: var(--accent); color: #082f49; }
  .btn-secondary { background: var(--surface-2); color: var(--text); border: 1px solid var(--border); }
  .btn-secondary:hover:not(:disabled) { border-color: var(--accent); }
  .btn-ghost { background: transparent; color: var(--muted); padding: 4px 8px; font-size: 0.8rem; }
  .btn-ghost:hover { color: var(--err); }
  .chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
  .chip {
    display: inline-flex; align-items: center; gap: 6px;
    background: var(--surface-2); border: 1px solid var(--border);
    border-radius: 999px; padding: 5px 10px 5px 12px; font-size: 0.85rem;
  }
  .chip.active { border-color: var(--accent); background: rgba(56, 189, 248, 0.12); }
  .chip button.switch-chip {
    background: transparent; color: var(--text); padding: 0; font-weight: 500;
  }
  .chip button.switch-chip:hover { color: var(--accent); }
  .toggle-row {
    display: flex; flex-wrap: wrap; gap: 16px; align-items: center;
    margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border);
    font-size: 0.88rem; color: var(--muted);
  }
  label.chk { display: inline-flex; align-items: center; gap: 7px; cursor: pointer; color: var(--text); }
  pre.logs {
    background: #070b16; border: 1px solid var(--border); border-radius: 10px;
    padding: 12px; margin: 0; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 0.8rem; line-height: 1.45; color: #cbd5e1;
    max-height: 360px; overflow: auto; white-space: pre-wrap; word-break: break-word;
  }
  table { width: 100%; border-collapse: collapse; font-size: 0.86rem; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 500; }
  .badge {
    display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.75rem; font-weight: 600;
  }
  .badge.succeeded { background: rgba(34, 197, 94, 0.16); color: #86efac; }
  .badge.failed { background: rgba(239, 68, 68, 0.16); color: #fca5a5; }
  .badge.building { background: rgba(245, 158, 11, 0.16); color: #fcd34d; }
  .msg { margin-top: 10px; font-size: 0.86rem; color: #fca5a5; min-height: 1.1em; }
  .msg.ok { color: #86efac; }
  .login-box { max-width: 420px; margin: 12vh auto; }
  .hidden { display: none !important; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
</style>
</head>
<body>
<div class="wrap">
  <div id="loginView" class="card login-box hidden">
    <h2>AI Studio Deploy Switcher</h2>
    <p class="sub">Enter your deploy token to manage <strong>ntnu.duckdns.org</strong>.</p>
    <form id="loginForm" class="row" style="margin-top:14px">
      <input id="tokenInput" type="password" class="grow" placeholder="Deploy token" autocomplete="current-password" required />
      <button type="submit" class="btn-primary">Sign In</button>
    </form>
    <div id="loginMsg" class="msg"></div>
  </div>

  <div id="appView" class="hidden">
    <header>
      <div>
        <h1>AI Studio Repo Switcher</h1>
        <div class="sub">Builds natively on Oracle VM (arm64 Node 22) &rarr; k3s</div>
      </div>
      <div class="row">
        <a id="liveLink" class="live-link" href="https://ntnu.duckdns.org" target="_blank" rel="noopener">
          <span id="podDot" class="dot"></span>
          <span>ntnu.duckdns.org &nearr;</span>
        </a>
        <button id="logoutBtn" class="btn-secondary" type="button">Sign Out</button>
      </div>
    </header>

    <div class="card">
      <h2>
        <span>Current Deployment</span>
        <span id="buildBadge" class="badge succeeded">idle</span>
      </h2>
      <div class="grid">
        <div class="stat">
          <div class="k">Targeted Repo</div>
          <div id="curRepo" class="v">—</div>
        </div>
        <div class="stat">
          <div class="k">Deployed Commit</div>
          <div id="curCommit" class="v">—</div>
        </div>
        <div class="stat">
          <div class="k">Pod Health</div>
          <div id="curPod" class="v">—</div>
        </div>
        <div class="stat">
          <div class="k">Auto-Poll</div>
          <div id="curPoll" class="v">—</div>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>Switch Targeted AI Studio Git Repo</h2>
      <form id="switchForm" class="row">
        <input id="repoInput" type="text" class="grow" placeholder="https://github.com/givilamer2/NTNU-Campus or owner/repo" required />
        <input id="branchInput" type="text" class="branch" placeholder="main" value="main" />
        <button id="switchBtn" type="submit" class="btn-primary">Switch &amp; Deploy</button>
        <button id="rebuildBtn" type="button" class="btn-secondary">Rebuild Now</button>
      </form>
      <div id="formMsg" class="msg"></div>

      <div id="presetsWrap" class="chips"></div>

      <div class="toggle-row">
        <label class="chk">
          <input id="autoToggle" type="checkbox" />
          Auto-rebuild on new commits
        </label>
        <label class="chk">
          Poll every
          <input id="pollSecInput" type="number" min="15" max="600" style="width:74px;padding:4px 8px" />
          sec
        </label>
        <label class="chk">
          <input id="ignoreDfToggle" type="checkbox" />
          Force universal Node 22 Dockerfile
        </label>
        <button id="saveCfgBtn" type="button" class="btn-secondary" style="padding:6px 12px;font-size:0.82rem">Save Settings</button>
        <button id="pollNowBtn" type="button" class="btn-secondary" style="padding:6px 12px;font-size:0.82rem">Check Now</button>
      </div>
    </div>

    <div class="card">
      <h2>
        <span id="logTitle">Build Logs</span>
        <button id="refreshLogBtn" type="button" class="btn-secondary" style="padding:5px 10px;font-size:0.8rem">Refresh</button>
      </h2>
      <pre id="logOutput" class="logs">No build logs yet.</pre>
    </div>

    <div class="card">
      <h2>Recent Builds</h2>
      <div style="overflow-x:auto">
        <table>
          <thead>
            <tr>
              <th>Status</th>
              <th>Repository</th>
              <th>Commit</th>
              <th>Trigger</th>
              <th>Duration</th>
              <th>When (UTC)</th>
              <th></th>
            </tr>
          </thead>
          <tbody id="historyBody"></tbody>
        </table>
      </div>
    </div>
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);
let selectedLogBuildId = null;
let lastStatus = null;
let formDirty = false;

async function api(path, opts = {}) {
  const res = await fetch(path, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
    ...opts,
  });
  if (res.status === 401) {
    showLogin();
    throw new Error('Unauthorized');
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function showLogin() {
  $('loginView').classList.remove('hidden');
  $('appView').classList.add('hidden');
}

function showApp() {
  $('loginView').classList.add('hidden');
  $('appView').classList.remove('hidden');
}

function setMsg(el, text, ok = false) {
  el.textContent = text || '';
  el.className = 'msg' + (ok ? ' ok' : '');
}

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function renderStatus(s) {
  lastStatus = s;
  showApp();

  $('liveLink').href = s.liveUrl;
  const pod = s.pod || {};
  $('podDot').className = 'dot ' + (pod.ready ? '' : (pod.phase === 'Pending' ? 'warn' : 'err'));
  $('curPod').textContent = pod.ready ? `Ready (${pod.restarts} restarts)` : `${pod.phase || 'Unknown'} (${pod.restarts || 0} restarts)`;

  const active = s.activeBuild;
  const badge = $('buildBadge');
  if (active) {
    badge.textContent = `building ${active.slug}…`;
    badge.className = 'badge building';
  } else if (s.history && s.history[0] && s.history[0].status === 'failed') {
    badge.textContent = 'last build failed';
    badge.className = 'badge failed';
  } else {
    badge.textContent = 'idle';
    badge.className = 'badge succeeded';
  }

  const t = s.target;
  $('curRepo').innerHTML = `<a href="${escapeHtml(t.repoUrl)}" target="_blank" rel="noopener">${escapeHtml(t.slug)}</a> <span class="mono" style="color:var(--muted)">@${escapeHtml(t.branch)}</span>`;

  const cur = s.current;
  if (cur && cur.sha) {
    $('curCommit').innerHTML = `<a class="mono" href="${escapeHtml(cur.repoUrl)}/commit/${escapeHtml(cur.sha)}" target="_blank" rel="noopener">${escapeHtml(cur.shortSha)}</a><div style="font-size:0.78rem;color:var(--muted);font-weight:400;margin-top:2px">${escapeHtml(cur.commitMessage || '')}</div>`;
  } else {
    $('curCommit').textContent = 'Pending first deployer build';
  }

  const poll = s.poll || {};
  if (poll.lastPollError) {
    $('curPoll').innerHTML = `<span style="color:#fca5a5">${escapeHtml(poll.lastPollError)}</span>`;
  } else {
    $('curPoll').textContent = t.autoDeploy
      ? `On (${t.pollIntervalSec}s) · ${poll.lastPollAt ? poll.lastPollAt.replace('T', ' ').replace('Z', '') : 'waiting'}`
      : 'Paused';
  }

  if (!formDirty) {
    $('repoInput').value = t.repoUrl;
    $('branchInput').value = t.branch;
    $('autoToggle').checked = t.autoDeploy;
    $('pollSecInput').value = t.pollIntervalSec;
    $('ignoreDfToggle').checked = t.ignoreRepoDockerfile;
  }

  // Presets
  const wrap = $('presetsWrap');
  wrap.innerHTML = '';
  for (const p of s.presets || []) {
    const isActive = p.slug.toLowerCase() === t.slug.toLowerCase() && p.branch === t.branch;
    const chip = document.createElement('div');
    chip.className = 'chip' + (isActive ? ' active' : '');
    chip.innerHTML = `
      <button type="button" class="switch-chip" title="Switch to ${escapeHtml(p.repoUrl)} (${escapeHtml(p.branch)})">
        ${escapeHtml(p.slug)}<span style="color:var(--muted)">@${escapeHtml(p.branch)}</span>
      </button>
      <button type="button" class="btn-ghost" title="Remove preset">&times;</button>
    `;
    chip.querySelector('.switch-chip').onclick = () => switchTo(p.repoUrl, p.branch);
    chip.querySelector('.btn-ghost').onclick = async () => {
      await api('/api/presets', { method: 'DELETE', body: JSON.stringify({ slug: p.slug, branch: p.branch }) });
      refreshAll();
    };
    wrap.appendChild(chip);
  }

  // History
  const tbody = $('historyBody');
  tbody.innerHTML = '';
  for (const h of s.history || []) {
    const tr = document.createElement('tr');
    const shaCell = h.sha
      ? `<a class="mono" style="color:var(--accent);text-decoration:none" href="${escapeHtml(h.repoUrl)}/commit/${escapeHtml(h.sha)}" target="_blank" rel="noopener">${escapeHtml(h.shortSha)}</a>`
      : '—';
    tr.innerHTML = `
      <td><span class="badge ${escapeHtml(h.status)}">${escapeHtml(h.status)}</span></td>
      <td>${escapeHtml(h.slug)}<span style="color:var(--muted)">@${escapeHtml(h.branch)}</span></td>
      <td>${shaCell}</td>
      <td>${escapeHtml(h.trigger)}</td>
      <td>${h.durationSec != null ? escapeHtml(h.durationSec) + 's' : '—'}</td>
      <td class="mono" style="color:var(--muted)">${escapeHtml((h.startedAt || '').replace('T', ' ').replace('Z', ''))}</td>
      <td><button type="button" class="btn-secondary" style="padding:4px 10px;font-size:0.78rem">Logs</button></td>
    `;
    tr.querySelector('button').onclick = () => {
      selectedLogBuildId = h.id;
      loadLogs();
    };
    tbody.appendChild(tr);
  }
}

async function loadLogs() {
  try {
    const q = selectedLogBuildId ? `?buildId=${encodeURIComponent(selectedLogBuildId)}` : '';
    const data = await api('/api/logs' + q);
    $('logTitle').textContent = data.buildId ? `Build Logs — ${data.buildId}` : 'Build Logs';
    const pre = $('logOutput');
    const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
    pre.textContent = data.logs || 'No logs yet.';
    if (atBottom) pre.scrollTop = pre.scrollHeight;
  } catch (_) {}
}

async function switchTo(repoUrl, branch) {
  setMsg($('formMsg'), 'Queueing build on Oracle VM…', true);
  selectedLogBuildId = null;
  formDirty = false;
  try {
    await api('/api/switch', { method: 'POST', body: JSON.stringify({ repoUrl, branch }) });
    setMsg($('formMsg'), `Switched to ${repoUrl} (${branch}) — building on Oracle VM.`, true);
    refreshAll();
  } catch (err) {
    setMsg($('formMsg'), err.message);
  }
}

async function refreshAll() {
  try {
    const s = await api('/api/status');
    renderStatus(s);
    if (s.activeBuild && !selectedLogBuildId) {
      await loadLogs();
    } else if (!selectedLogBuildId && s.history && s.history.length > 0) {
      await loadLogs();
    }
  } catch (_) {}
}

$('loginForm').onsubmit = async (e) => {
  e.preventDefault();
  setMsg($('loginMsg'), '');
  try {
    await api('/api/login', { method: 'POST', body: JSON.stringify({ token: $('tokenInput').value.trim() }) });
    $('tokenInput').value = '';
    refreshAll();
  } catch (err) {
    setMsg($('loginMsg'), err.message || 'Invalid token');
  }
};

$('logoutBtn').onclick = async () => {
  await fetch('/api/logout', { method: 'POST', credentials: 'same-origin' });
  showLogin();
};

for (const id of ['repoInput', 'branchInput', 'autoToggle', 'pollSecInput', 'ignoreDfToggle']) {
  $(id).addEventListener('input', () => { formDirty = true; });
  $(id).addEventListener('change', () => { formDirty = true; });
}

$('switchForm').onsubmit = async (e) => {
  e.preventDefault();
  await switchTo($('repoInput').value.trim(), $('branchInput').value.trim() || 'main');
};

$('rebuildBtn').onclick = async () => {
  selectedLogBuildId = null;
  setMsg($('formMsg'), 'Triggering rebuild on Oracle VM…', true);
  try {
    await api('/api/deploy', { method: 'POST', body: '{}' });
    setMsg($('formMsg'), 'Rebuild queued on Oracle VM.', true);
    refreshAll();
  } catch (err) {
    setMsg($('formMsg'), err.message);
  }
};

$('saveCfgBtn').onclick = async () => {
  try {
    await api('/api/config', {
      method: 'POST',
      body: JSON.stringify({
        autoDeploy: $('autoToggle').checked,
        pollIntervalSec: Number($('pollSecInput').value) || 45,
        ignoreRepoDockerfile: $('ignoreDfToggle').checked,
      }),
    });
    formDirty = false;
    setMsg($('formMsg'), 'Settings saved.', true);
    refreshAll();
  } catch (err) {
    setMsg($('formMsg'), err.message);
  }
};

$('pollNowBtn').onclick = async () => {
  try {
    await api('/api/poll', { method: 'POST', body: '{}' });
    setMsg($('formMsg'), 'Checked remote repository for new commits.', true);
    setTimeout(refreshAll, 1200);
  } catch (err) {
    setMsg($('formMsg'), err.message);
  }
};

$('refreshLogBtn').onclick = () => loadLogs();

refreshAll();
setInterval(() => {
  if (!$('appView').classList.contains('hidden')) {
    refreshAll();
  }
}, 2500);
</script>
</body>
</html>
"""


def token_digest(token: str) -> str:
    return hashlib.sha256(f"ai-studio-deployer:{token}".encode("utf-8")).hexdigest()


def make_handler(state: DeployerState):
    expected_cookie = token_digest(DEPLOY_TOKEN) if DEPLOY_TOKEN else ""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep journald logs tidy; only log errors or non-GET requests
            if self.command != "GET" or (len(args) >= 2 and str(args[1]).startswith(("4", "5"))):
                super().log_message(fmt, *args)

        def _is_authed(self) -> bool:
            if not DEPLOY_TOKEN:
                return False
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                candidate = auth[7:].strip()
                if hmac.compare_digest(candidate, DEPLOY_TOKEN):
                    return True
            raw_cookie = self.headers.get("Cookie", "")
            if raw_cookie:
                c = http.cookies.SimpleCookie()
                try:
                    c.load(raw_cookie)
                except Exception:
                    return False
                morsel = c.get(COOKIE_NAME)
                if morsel and hmac.compare_digest(morsel.value, expected_cookie):
                    return True
            return False

        def _send_json(self, payload: Any, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html: str, status: int = 200) -> None:
            body = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > 65536:
                raise ValueError("Request body too large.")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            if not raw.strip():
                return {}
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON object expected.")
            return data

        def _set_session_cookie_header(self) -> str:
            return f"{COOKIE_NAME}={expected_cookie}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=2592000"

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/healthz":
                self._send_json({"ok": True})
                return

            # Magic link login: /?token=<DEPLOY_TOKEN> sets cookie and redirects to /
            if path == "/" and "token" in qs:
                cand = (qs["token"][0] or "").strip()
                if DEPLOY_TOKEN and hmac.compare_digest(cand, DEPLOY_TOKEN):
                    self.send_response(HTTPStatus.FOUND)
                    self.send_header("Location", "/")
                    self.send_header("Set-Cookie", self._set_session_cookie_header())
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

            if path == "/":
                self._send_html(HTML_UI)
                return

            if not self._is_authed():
                self._send_json({"error": "Unauthorized"}, status=401)
                return

            if path == "/api/status":
                self._send_json(state.snapshot())
                return

            if path == "/api/logs":
                req_id = (qs.get("buildId", [""])[0] or "").strip()
                with state.lock:
                    if not req_id and state.active_build is not None:
                        self._send_json({
                            "buildId": state.active_build["id"],
                            "active": True,
                            "logs": "\n".join(state.active_log_lines),
                        })
                        return
                    if not req_id and state.data.get("history"):
                        req_id = state.data["history"][0]["id"]
                if req_id and re.match(r"^[0-9]+-[a-f0-9]+$", req_id):
                    log_file = BUILDS_DIR / f"{req_id}.log"
                    if log_file.is_file():
                        content = log_file.read_text(encoding="utf-8", errors="replace")
                        self._send_json({"buildId": req_id, "active": False, "logs": content[-60000:]})
                        return
                self._send_json({"buildId": req_id or None, "active": False, "logs": ""})
                return

            self._send_json({"error": "Not found"}, status=404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/api/login":
                try:
                    body = self._read_json()
                    cand = str(body.get("token", "")).strip()
                    if DEPLOY_TOKEN and hmac.compare_digest(cand, DEPLOY_TOKEN):
                        self._send_json({"ok": True}, extra_headers={"Set-Cookie": self._set_session_cookie_header()})
                        return
                    self._send_json({"error": "Invalid deploy token."}, status=401)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/logout":
                self._send_json(
                    {"ok": True},
                    extra_headers={"Set-Cookie": f"{COOKIE_NAME}=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0"},
                )
                return

            if not self._is_authed():
                self._send_json({"error": "Unauthorized"}, status=401)
                return

            try:
                body = self._read_json()
                if path == "/api/switch":
                    repo_url = str(body.get("repoUrl", "")).strip()
                    branch = body.get("branch")
                    req = state.enqueue_build(repo_url=repo_url, branch=branch, trigger="switch")
                    self._send_json({"ok": True, "queued": req})
                    return

                if path == "/api/deploy":
                    req = state.enqueue_build(trigger="manual")
                    self._send_json({"ok": True, "queued": req})
                    return

                if path == "/api/config":
                    with state.lock:
                        if "autoDeploy" in body:
                            state.data["autoDeploy"] = bool(body["autoDeploy"])
                        if "pollIntervalSec" in body:
                            sec = int(body["pollIntervalSec"])
                            state.data["pollIntervalSec"] = max(15, min(600, sec))
                        if "ignoreRepoDockerfile" in body:
                            state.data["ignoreRepoDockerfile"] = bool(body["ignoreRepoDockerfile"])
                        state.save()
                    state.poll_event.set()
                    self._send_json({"ok": True})
                    return

                if path == "/api/poll":
                    state.poll_event.set()
                    self._send_json({"ok": True})
                    return

                self._send_json({"error": "Not found"}, status=404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if not self._is_authed():
                self._send_json({"error": "Unauthorized"}, status=401)
                return
            if parsed.path == "/api/presets":
                try:
                    body = self._read_json()
                    state.remove_preset(str(body.get("slug", "")), str(body.get("branch", "main")))
                    self._send_json({"ok": True})
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return
            self._send_json({"error": "Not found"}, status=404)

    return Handler


def main() -> None:
    if not DEPLOY_TOKEN:
        raise SystemExit("DEPLOY_TOKEN must be set in environment.")
    state = DeployerState()
    runner = BuildRunner(state)
    runner.start()
    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), make_handler(state))
    print(f"ai-studio-deployer listening on http://{BIND_HOST}:{BIND_PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()

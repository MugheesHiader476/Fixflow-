"""FixFlow sandbox runner: clone one repository, apply an agent's proposed files, run the owner's test command.

This file runs alone in its own container (Dockerfile.runner) and must import only the standard library: the
runner has no database URL, no provider credentials and no FixFlow code. It polls the backend's internal sandbox
API with RUNNER_TOKEN, receives one job at a time with a short-lived read-only clone token, and returns the exit
code, the output tail and the diff. Repository code is untrusted: it runs as an unprivileged user in a throwaway
directory, under a timeout, with the container's CPU, memory and process limits.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess  # nosec B404 - running the owner's test command in this container is the purpose
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

CLONE_PREFIX = "https://github.com/"
POLL_SECONDS = 5


def log(message: str) -> None:
    print(json.dumps({"event": "sandbox_runner", "message": message}), flush=True)


def safe_target(root: Path, relative: str) -> Path:
    target = (root / relative).resolve()
    if not target.is_relative_to(root.resolve()) or ".git" in Path(relative).parts:
        raise ValueError("File path escapes the repository")
    return target


def tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else "...[earlier output truncated]...\n" + text[-limit:]


def git(arguments: list[str], cwd: Path, env: dict[str, str], timeout: int = 300) -> str:
    # Fixed git executable on the container's PATH; arguments are not shell-parsed.
    result = subprocess.run(  # nosec B603 B607
        ["git", *arguments],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,  # nosec
    )
    if result.returncode != 0:
        raise RuntimeError("git " + arguments[0] + " failed: " + tail(result.stderr, 2000))
    return result.stdout


def clean_env(home: Path) -> dict[str, str]:
    """Repository commands see no runner token and no inherited secrets."""
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "CI": "true",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        "GIT_TERMINAL_PROMPT": "0",
    }


def run_command(command: str, cwd: Path, env: dict[str, str], timeout: float) -> tuple[int | None, str, bool]:
    # The owner's configured command, run inside the sandbox container.
    process = subprocess.Popen(  # nosec B602 B603
        ["/bin/sh", "-c", command],  # nosec B603
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(timeout=max(1.0, timeout))
        return process.returncode, output or "", False
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
        return None, output or "", True


def execute(job: dict[str, Any], allow_local: bool = False) -> dict[str, Any]:
    clone_url = str(job["clone_url"])
    if not (clone_url.startswith(CLONE_PREFIX) or (allow_local and clone_url.startswith("file://"))):
        return {"status": "error", "exit_code": None, "output": "Clone URL is not a GitHub repository", "diff": ""}
    limit = int(job.get("max_output_chars", 12000))
    deadline = time.monotonic() + int(job.get("timeout_seconds", 600))
    work = Path(tempfile.mkdtemp(prefix="fixflow-job-"))
    try:
        env = clean_env(work / "home")
        (work / "home").mkdir()
        repo = work / "repo"
        clone_env = dict(env)
        token = str(job.get("token") or "")
        auth = ["-c", "http.extraHeader=Authorization: Basic " + _basic(token)] if token else []
        # A full clone: later git commands run without the token, so nothing may be fetched lazily.
        git([*auth, "clone", "--quiet", "--no-tags", clone_url, str(repo)], work, clone_env)
        git(["checkout", "--quiet", "--detach", str(job["base_sha"])], repo, env)
        for item in job.get("files", []):
            target = safe_target(repo, str(item["path"]))
            if item.get("content") is None:
                target.unlink(missing_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(item["content"]), encoding="utf-8")
        git(["add", "-A"], repo, env)
        diff = git(["diff", "--cached", "--stat", "--patch"], repo, env)
        output = ""
        for label, command in (("setup", str(job.get("setup_command") or "")), ("test", str(job["test_command"]))):
            if not command:
                continue
            code, text, timed_out = run_command(command, repo, env, deadline - time.monotonic())
            output += f"$ {command}\n{text}\n"
            if timed_out:
                return {"status": "timeout", "exit_code": None, "output": tail(output, limit), "diff": diff}
            if code != 0:
                status = "error" if label == "setup" else "failed"
                return {"status": status, "exit_code": code, "output": tail(output, limit), "diff": diff}
        return {"status": "passed", "exit_code": 0, "output": tail(output, limit), "diff": diff}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        return {"status": "error", "exit_code": None, "output": tail(str(error), limit), "diff": ""}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _basic(token: str) -> str:
    import base64  # noqa: PLC0415

    return base64.b64encode(("x-access-token:" + token).encode()).decode()


def request(method: str, url: str, token: str, body: dict[str, Any] | None = None) -> dict[str, Any] | None:
    data = json.dumps(body).encode() if body is not None else None
    message = urllib.request.Request(
        url, data=data, method=method, headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    )
    with urllib.request.urlopen(message, timeout=30) as response:  # nosec B310
        if response.status == 204:
            return None
        parsed = json.loads(response.read() or b"null")
        return parsed if isinstance(parsed, dict) else None


def hide_process_memory() -> None:
    """Mark this process non-dumpable so test commands running as the same user cannot read its environment or
    memory (and with them the runner token) through /proc or ptrace. Children start dumpable but hold no token."""
    if not sys.platform.startswith("linux"):
        return
    import ctypes  # noqa: PLC0415

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE = 4
        raise OSError(ctypes.get_errno(), "could not protect the runner process")


def main() -> int:
    backend = os.environ.get("RUNNER_BACKEND_URL", "http://backend:8000").rstrip("/")
    if not backend.startswith(("http://", "https://")):
        log("RUNNER_BACKEND_URL must be an http(s) address")
        return 2
    hide_process_memory()
    token = os.environ.get("RUNNER_TOKEN", "")
    if len(token) < 32:
        log("RUNNER_TOKEN is not set; the sandbox stays idle")
        while True:
            time.sleep(3600)
    os.environ.pop("RUNNER_TOKEN", None)
    log("waiting for sandbox jobs")
    while True:
        try:
            job = request("POST", backend + "/internal/sandbox/jobs/claim", token)
            if not job:
                time.sleep(POLL_SECONDS)
                continue
            result = execute(job)
            request("POST", f"{backend}/internal/sandbox/jobs/{job['job_id']}/result", token, result)
            log(f"job {job['job_id']} finished: {result['status']}")
        except (urllib.error.URLError, OSError, ValueError, KeyError) as error:
            log("backend unavailable: " + type(error).__name__)
            time.sleep(POLL_SECONDS * 3)


if __name__ == "__main__":
    sys.exit(main())

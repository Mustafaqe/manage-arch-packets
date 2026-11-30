"""Installers, curl workflow, bin manager actions, and uninstallers for ArchVault."""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import pty
import queue
import re
import select
import shlex
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from .db import Database
from .scanners import detect_file_kind, dir_size_bytes

CACHE_DIR = Path.home() / ".cache" / "archvault"
STAGING_DIR = CACHE_DIR / "staging"
LOCAL_BIN_DIR = Path.home() / ".local" / "bin"
USR_LOCAL_BIN_DIR = Path("/usr/local/bin")
LOCAL_OPT_DIR = Path.home() / ".local" / "opt"
LOCAL_APPS_DIR = Path.home() / ".local" / "share" / "applications"
LOCAL_ICONS_DIR = Path.home() / ".local" / "share" / "icons" / "archvault"

ICON_EXTENSIONS = (".svg", ".png", ".jpg", ".jpeg", ".webp", ".ico", ".xpm", ".svgz")
_ICON_MIME_MAP = {
    ".svg": "image/svg+xml",
    ".svgz": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".xpm": "image/x-xpixmap",
}
MAX_ICON_BYTES = 16 * 1024 * 1024
_DEFAULT_DESKTOP_ICON = "application-x-executable"
_THEME_ICON_SUGGESTIONS = (
    "utilities-terminal",
    "system-run",
    "code",
    "accessories-text-editor",
    "applications-development",
    "applications-internet",
    "applications-graphics",
    "applications-multimedia",
    "applications-games",
    "archvault",
)

_CRITICAL_PACKAGES = {
    "base",
    "base-devel",
    "linux",
    "linux-cachyos",
    "systemd",
    "glibc",
    "pacman",
    "bash",
    "coreutils",
    "filesystem",
    "mkinitcpio",
    "grub",
    "limine",
}

_ARCHIVE_EXTS = (".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2", ".tar.zst", ".tzst", ".zip", ".7z")


def sanitize_cmd_name(raw: str) -> str:
    """Turn a filename/URL stem into a clean bin command name."""
    name = Path(raw).name
    for ext in (*_ARCHIVE_EXTS, ".appimage", ".AppImage", ".sh", ".py", ".js", ".bin", ".run"):
        if name.lower().endswith(ext.lower()):
            name = name[: -len(ext)]
            break
    # Strip trailing arch/platform/version noise like -x86_64, _linux_amd64, -v1.2.3
    name = re.sub(
        r"([-_](?:v?\d+\.\d+(?:\.\d+)?|x86_64|amd64|x64|linux|musl|gnu|unknown|pc|appimage|bin))+$",
        "",
        name,
        flags=re.IGNORECASE,
    )
    name = re.sub(r"[^A-Za-z0-9._+-]+", "-", name).strip("-.")
    return name or "app"


def validate_cmd_name(name: str) -> str:
    """Ensure command name is a safe single path component."""
    cleaned = name.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or cleaned in (".", ".."):
        raise ValueError("Invalid command name: must be a single filename without slashes.")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,95}$", cleaned):
        raise ValueError("Command name must start with alphanumeric and contain only [A-Za-z0-9._+-].")
    return cleaned


def move_to_trash(path: Path) -> Path:
    """Move a file/symlink/directory to Freedesktop Trash (~/.local/share/Trash)."""
    trash_dir = Path.home() / ".local" / "share" / "Trash"
    files_dir = trash_dir / "files"
    info_dir = trash_dir / "info"
    files_dir.mkdir(parents=True, exist_ok=True)
    info_dir.mkdir(parents=True, exist_ok=True)

    base = path.name
    candidate = files_dir / base
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = files_dir / f"{base}.{counter}"
        counter += 1

    info_path = info_dir / f"{candidate.name}.trashinfo"
    deletion_date = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    encoded_orig = urllib.parse.quote(str(path), safe="/")
    info_path.write_text(
        f"[Trash Info]\nPath={encoded_orig}\nDeletionDate={deletion_date}\n",
        encoding="utf-8",
    )
    shutil.move(str(path), str(candidate))
    return candidate


def _run_privileged(cmd: list[str], log_fn: Callable[[str], None] | None = None) -> tuple[int, str]:
    """Run a root-required command using pkexec."""
    if not shutil.which("pkexec"):
        msg = "pkexec not found on PATH; cannot escalate privileges."
        if log_fn:
            log_fn(msg)
        return 127, msg
    full = ["pkexec", *cmd]
    if log_fn:
        log_fn(f"$ {' '.join(shlex.quote(c) for c in full)}")
    proc = subprocess.Popen(
        full,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        stripped = line.rstrip("\n")
        lines.append(stripped)
        if log_fn:
            log_fn(stripped)
    rc = proc.wait()
    return rc, "\n".join(lines)


def _stream_subprocess(
    cmd: list[str],
    log_fn: Callable[[str], None],
    cwd: str | None = None,
    use_pty: bool = False,
) -> int:
    """Execute a command and stream output lines in real time."""
    log_fn(f"$ {' '.join(shlex.quote(c) for c in cmd)}")
    if not use_pty:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            log_fn(line.rstrip("\r\n"))
        return proc.wait()

    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
        start_new_session=True,
    )
    os.close(slave_fd)
    buf = ""
    try:
        while True:
            rlist, _, _ = select.select([master_fd], [], [], 0.1)
            if rlist:
                try:
                    chunk = os.read(master_fd, 4096).decode("utf-8", errors="replace")
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    clean = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line).rstrip("\r")
                    if clean:
                        log_fn(clean)
            elif proc.poll() is not None:
                break
        if buf.strip():
            clean = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", buf).rstrip("\r")
            if clean:
                log_fn(clean)
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass
    return proc.wait()


@dataclass
class Job:
    id: str
    kind: str
    title: str
    status: str = "running"
    logs: list[str] = field(default_factory=list)
    progress: int | None = None
    result: dict[str, Any] | None = None
    error: str = ""
    _cond: threading.Condition = field(default_factory=threading.Condition)

    def push_log(self, line: str, progress: int | None = None) -> None:
        with self._cond:
            self.logs.append(line)
            if progress is not None:
                self.progress = progress
            self._cond.notify_all()

    def finish(self, result: dict[str, Any] | None = None) -> None:
        with self._cond:
            self.status = "done"
            self.progress = 100
            self.result = result or {}
            self._cond.notify_all()

    def fail(self, error: str) -> None:
        with self._cond:
            self.status = "error"
            self.error = error
            self.logs.append(f"[ERROR] {error}")
            self._cond.notify_all()

    def snapshot(self) -> dict[str, Any]:
        with self._cond:
            return {
                "id": self.id,
                "kind": self.kind,
                "title": self.title,
                "status": self.status,
                "progress": self.progress,
                "logs": list(self.logs),
                "result": self.result,
                "error": self.error,
            }


class JobManager:
    """Manages async jobs and Server-Sent Event streams for UI feedback."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def start_job(self, kind: str, title: str, worker: Callable[[Job], dict[str, Any] | None]) -> Job:
        job_id = uuid.uuid4().hex[:12]
        job = Job(id=job_id, kind=kind, title=title)
        with self._lock:
            self._jobs[job_id] = job

        def _runner() -> None:
            try:
                res = worker(job)
                job.finish(res)
            except Exception as exc:
                job.fail(str(exc))

        t = threading.Thread(target=_runner, daemon=True)
        t.start()
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def stream_sse(self, job_id: str) -> Iterator[str]:
        job = self.get(job_id)
        if not job:
            yield f"data: {json.dumps({'type': 'error', 'error': 'Job not found'})}\n\n"
            return

        sent_idx = 0
        last_progress = None
        while True:
            with job._cond:
                while sent_idx >= len(job.logs) and job.progress == last_progress and job.status == "running":
                    job._cond.wait(timeout=1.0)
                    if sent_idx >= len(job.logs) and job.status == "running":
                        break
                new_logs = job.logs[sent_idx:]
                sent_idx = len(job.logs)
                cur_progress = job.progress
                cur_status = job.status
                cur_result = job.result
                cur_error = job.error

            if new_logs or cur_progress != last_progress:
                last_progress = cur_progress
                payload = {
                    "type": "update",
                    "status": cur_status,
                    "progress": cur_progress,
                    "logs": new_logs,
                }
                yield f"data: {json.dumps(payload)}\n\n"
            elif cur_status == "running":
                yield ": keepalive\n\n"

            if cur_status in ("done", "error"):
                yield f"data: {json.dumps({'type': 'complete', 'status': cur_status, 'result': cur_result, 'error': cur_error})}\n\n"
                return


def _score_github_asset(name: str) -> int:
    lower = name.lower()
    score = 0
    if any(bad in lower for bad in (".sha256", ".sha512", ".sig", ".asc", ".deb", ".rpm", ".msi", ".exe", ".dmg", "darwin", "macos", "windows", "arm64", "aarch64", "armv7", "i386", "i686")):
        score -= 100
    if any(good in lower for good in ("linux", "x86_64", "amd64", "x64")):
        score += 40
    if lower.endswith(".appimage"):
        score += 35
    elif lower.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar.zst")):
        score += 30
    elif lower.endswith(".zip"):
        score += 20
    elif "." not in name:
        score += 25
    return score


def inspect_curl_input(raw_input: str) -> dict[str, Any]:
    """Analyze a pasted curl command, URL, or GitHub owner/repo slug."""
    text = raw_input.strip()
    if not text:
        raise ValueError("Please enter a URL, curl command, or GitHub owner/repo.")

    # 1. Detect curl command like `curl -fsSL https://... | sh`
    if text.lower().startswith("curl ") or ("|" in text and "http" in text):
        url_m = re.search(r"https?://[^\s'\"|;]+", text)
        if not url_m:
            raise ValueError("Could not find an http(s) URL inside the curl command.")
        url = url_m.group(0)
        shell = "bash" if re.search(r"\|\s*(sudo\s+)?bash\b", text) else "sh"
        return {
            "mode": "script",
            "url": url,
            "shell": shell,
            "original_command": text,
            "filename": Path(urllib.parse.urlparse(url).path).name or "install.sh",
        }

    # 2. Detect GitHub owner/repo shorthand or repo URL (not direct release download)
    gh_match = re.match(
        r"^(?:https?://github\.com/)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git|/releases(?:/latest)?)?/?$",
        text,
    )
    if gh_match and "/releases/download/" not in text and "/archive/" not in text:
        repo = gh_match.group(1)
        api_url = f"https://api.github.com/repos/{repo}/releases/latest"
        res = subprocess.run(
            ["curl", "-fsSL", "-H", "Accept: application/vnd.github+json", api_url],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        if res.returncode != 0:
            raise ValueError(f"Failed to query GitHub release for {repo}: {res.stderr.strip() or 'not found'}")
        release = json.loads(res.stdout)
        assets = []
        for a in release.get("assets", []):
            aname = a.get("name", "")
            assets.append(
                {
                    "name": aname,
                    "url": a.get("browser_download_url", ""),
                    "size_bytes": int(a.get("size") or 0),
                    "score": _score_github_asset(aname),
                }
            )
        assets.sort(key=lambda x: x["score"], reverse=True)
        return {
            "mode": "github_release",
            "repo": repo,
            "tag": release.get("tag_name", ""),
            "title": release.get("name") or release.get("tag_name") or repo,
            "html_url": release.get("html_url", ""),
            "assets": assets,
        }

    # 3. Direct URL
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("URL must start with http:// or https://, or be a GitHub owner/repo.")

    head = subprocess.run(
        ["curl", "-fsSIL", "--max-time", "12", text],
        capture_output=True,
        text=True,
        check=False,
    )
    content_type = ""
    content_len = 0
    filename = Path(parsed.path).name or "download"
    for line in head.stdout.splitlines():
        low = line.lower()
        if low.startswith("content-type:"):
            content_type = line.split(":", 1)[1].strip()
        elif low.startswith("content-length:"):
            try:
                content_len = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif low.startswith("content-disposition:"):
            fn_m = re.search(r'filename="?([^";\r\n]+)"?', line, re.IGNORECASE)
            if fn_m:
                filename = Path(fn_m.group(1)).name

    is_script = filename.lower().endswith((".sh", ".bash")) or (
        "shellscript" in content_type.lower()
        or (filename == "install" and "text/" in content_type.lower())
    )
    return {
        "mode": "script" if is_script else "download",
        "url": text,
        "shell": "bash",
        "filename": filename,
        "suggested_cmd": sanitize_cmd_name(filename),
        "content_type": content_type,
        "size_bytes": content_len,
    }


def fetch_curl_script_preview(url: str) -> dict[str, Any]:
    """Download a remote shell script into memory without executing it, and audit patterns."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Invalid script URL.")
    res = subprocess.run(
        ["curl", "-fsSL", "--max-time", "25", "--max-filesize", "2097152", url.strip()],
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"curl failed ({res.returncode}): {err or 'download error'}")

    raw_bytes = res.stdout
    if b"\x00" in raw_bytes[:512]:
        raise ValueError("Remote URL returned a binary file, not a text shell script. Use Direct Download mode instead.")
    script_text = raw_bytes.decode("utf-8", errors="replace")

    warnings: list[str] = []
    checks = [
        (r"\bsudo\b|\bpkexec\b", "Requests elevated privileges (sudo/pkexec)"),
        (r"\brm\s+-[^\n]*rf\b", "Contains recursive force deletion (`rm -rf`)"),
        (r"/usr/local/bin|/usr/bin", "Writes to system bin directory"),
        (r"\.bashrc|\.zshrc|config\.fish|\.profile", "Modifies shell profile / PATH config"),
        (r"\bsystemctl\b", "Interacts with systemd services"),
        (r"\bcurl\b|\bwget\b", "Downloads additional payloads during execution"),
    ]
    for pattern, label in checks:
        if re.search(pattern, script_text):
            warnings.append(label)

    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    return {
        "url": url.strip(),
        "sha256": sha256,
        "size_bytes": len(raw_bytes),
        "line_count": len(script_text.splitlines()),
        "warnings": warnings,
        "script": script_text,
    }


def _snapshot_exec_locations() -> dict[str, set[str]]:
    dirs = [
        LOCAL_BIN_DIR,
        USR_LOCAL_BIN_DIR,
        Path.home() / ".cargo" / "bin",
        Path.home() / "go" / "bin",
        LOCAL_OPT_DIR,
        Path("/opt"),
    ]
    snap: dict[str, set[str]] = {}
    for d in dirs:
        if d.is_dir():
            try:
                snap[str(d)] = {p.name for p in d.iterdir()}
            except OSError:
                snap[str(d)] = set()
        else:
            snap[str(d)] = set()
    return snap


def run_curl_script_job(
    job: Job,
    db: Database,
    url: str,
    script_text: str,
    shell: str = "bash",
    extra_args: str = "",
) -> dict[str, Any]:
    """Execute a reviewed curl script with before/after bin snapshots and live logs."""
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    script_file = STAGING_DIR / f"script-{job.id}.sh"
    script_file.write_text(script_text, encoding="utf-8")
    os.chmod(script_file, 0o700)

    before = _snapshot_exec_locations()
    job.push_log(f"Captured pre-run snapshot across {len(before)} bin/opt directories.", progress=10)

    cmd = ["bash" if shell == "bash" else "sh", str(script_file)]
    if extra_args.strip():
        cmd.extend(shlex.split(extra_args))

    rc = _stream_subprocess(cmd, job.push_log, cwd=str(Path.home()), use_pty=True)
    after = _snapshot_exec_locations()

    added: list[dict[str, str]] = []
    for d_str, after_names in after.items():
        diff = sorted(after_names - before.get(d_str, set()))
        for name in diff:
            full = Path(d_str) / name
            added.append({"dir": d_str, "name": name, "path": str(full), "in_local_bin": d_str == str(LOCAL_BIN_DIR)})

    sha256 = hashlib.sha256(script_text.encode("utf-8")).hexdigest()
    for item in added:
        if item["dir"] in (str(LOCAL_BIN_DIR), str(USR_LOCAL_BIN_DIR)):
            db.add_tracked_app(
                {
                    "name": item["name"],
                    "bin_name": item["name"],
                    "source_type": "curl-script",
                    "install_method": "curl-pipe",
                    "source_url": url,
                    "sha256": sha256,
                    "bin_path": item["path"],
                    "size_bytes": dir_size_bytes(Path(item["path"])),
                }
            )

    db.log_event(
        action="curl_script",
        source="curl",
        name=added[0]["name"] if added else Path(urllib.parse.urlparse(url).path).name or url,
        details={"url": url, "exit_code": rc, "added": added},
    )

    if rc != 0:
        raise RuntimeError(f"Installer script exited with code {rc}")
    return {"exit_code": rc, "added": added, "url": url}


def stage_curl_download_job(job: Job, url: str) -> dict[str, Any]:
    """Download a file via curl with progress, extract if archive, and discover binaries."""
    stage_dir = STAGING_DIR / job.id
    stage_dir.mkdir(parents=True, exist_ok=True)
    parsed = urllib.parse.urlparse(url)
    fname = Path(parsed.path).name or "downloaded_app"
    dest_file = stage_dir / fname

    job.push_log(f"Downloading {url} -> {dest_file}", progress=5)

    # Stream curl stderr progress line-by-line via PTY or --write-out
    proc = subprocess.Popen(
        ["curl", "-fSL", "--progress-bar", "-o", str(dest_file), url],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    assert proc.stderr is not None
    buf = ""
    while True:
        ch = proc.stderr.read(64)
        if not ch:
            break
        buf += ch
        pct_matches = re.findall(r"(\d+(?:\.\d+)?)%", buf)
        if pct_matches:
            pct = min(85, max(5, int(float(pct_matches[-1]) * 0.8)))
            job.push_log(f"Downloading... {pct_matches[-1]}%", progress=pct)
            buf = buf[-32:]
    rc = proc.wait()
    if rc != 0 or not dest_file.is_file():
        raise RuntimeError(f"curl download failed (exit code {rc})")

    size_bytes = dest_file.stat().st_size
    sha256 = _file_sha256(dest_file)
    job.push_log(f"Downloaded {size_bytes:,} bytes (sha256: {sha256[:16]}...)", progress=88)

    extract_dir = stage_dir / "extracted"
    is_archive = _is_archive_name(fname)
    candidates: list[dict[str, Any]] = []

    icon_candidates: list[dict[str, Any]] = []

    if is_archive:
        extract_dir.mkdir(parents=True, exist_ok=True)
        job.push_log(f"Extracting archive {fname}...", progress=92)
        _safe_extract(dest_file, extract_dir)
        candidates = discover_executables_in_path(extract_dir)
        icon_candidates = discover_icons_in_path(extract_dir, preferred_name=sanitize_cmd_name(fname))
    else:
        os.chmod(dest_file, 0o755)
        kind = detect_file_kind(dest_file)
        candidates = [
            {
                "rel_path": fname,
                "abs_path": str(dest_file),
                "suggested_cmd": sanitize_cmd_name(fname),
                "kind": kind,
                "size_bytes": size_bytes,
            }
        ]

    job.push_log(f"Ready: found {len(candidates)} executable candidate(s).", progress=100)
    return {
        "staging_id": job.id,
        "url": url,
        "filename": fname,
        "downloaded_file": str(dest_file),
        "extracted_dir": str(extract_dir) if is_archive else "",
        "is_archive": is_archive,
        "size_bytes": size_bytes,
        "sha256": sha256,
        "suggested_name": sanitize_cmd_name(fname),
        "candidates": candidates,
        "icon_candidates": icon_candidates,
    }


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_archive_name(name: str) -> bool:
    low = name.lower()
    return any(low.endswith(ext) for ext in _ARCHIVE_EXTS)


def _safe_extract(archive_path: Path, dest_dir: Path) -> None:
    """Extract tar/zip/7z archive safely into dest_dir."""
    low = archive_path.name.lower()
    if low.endswith(".zip"):
        res = subprocess.run(["unzip", "-q", "-o", str(archive_path), "-d", str(dest_dir)], capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise RuntimeError(f"unzip failed: {res.stderr.strip()}")
    elif low.endswith(".7z"):
        res = subprocess.run(["7z", "x", "-y", f"-o{dest_dir}", str(archive_path)], capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise RuntimeError(f"7z failed: {res.stderr.strip()}")
    elif shutil.which("bsdtar"):
        res = subprocess.run(["bsdtar", "-xf", str(archive_path), "-C", str(dest_dir), "--no-same-owner"], capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise RuntimeError(f"bsdtar failed: {res.stderr.strip()}")
    else:
        res = subprocess.run(["tar", "-xf", str(archive_path), "-C", str(dest_dir)], capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise RuntimeError(f"tar failed: {res.stderr.strip()}")


def discover_executables_in_path(root: Path) -> list[dict[str, Any]]:
    """Find candidate executable files inside a directory or single file."""
    if root.is_file():
        return [
            {
                "rel_path": root.name,
                "abs_path": str(root),
                "suggested_cmd": sanitize_cmd_name(root.name),
                "kind": detect_file_kind(root),
                "size_bytes": root.stat().st_size,
            }
        ]

    candidates: list[dict[str, Any]] = []
    for cur_root, _, files in os.walk(root):
        for fname in sorted(files):
            fpath = Path(cur_root) / fname
            if fpath.is_symlink():
                continue
            low = fname.lower()
            if low.endswith((".so", ".a", ".o", ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".png", ".svg", ".1", ".man")):
                continue
            kind = detect_file_kind(fpath)
            is_exec = os.access(fpath, os.X_OK)
            if kind in ("elf", "appimage", "shell-script", "python-script", "js-script") or is_exec:
                rel = str(fpath.relative_to(root))
                score = 0
                if "/bin/" in f"/{rel}":
                    score += 30
                if kind in ("elf", "appimage"):
                    score += 20
                if "uninstall" in low or "test" in low:
                    score -= 40
                candidates.append(
                    {
                        "rel_path": rel,
                        "abs_path": str(fpath),
                        "suggested_cmd": sanitize_cmd_name(fname),
                        "kind": kind,
                        "size_bytes": fpath.stat().st_size,
                        "_score": score,
                    }
                )
    candidates.sort(key=lambda x: (-x["_score"], len(x["rel_path"])))
    for c in candidates:
        c.pop("_score", None)
    return candidates[:40]


def _unwrap_single_root(dir_path: Path) -> Path:
    """If an archive extracted into a single top-level folder, return that folder."""
    children = [p for p in dir_path.iterdir() if p.name != "__MACOSX"]
    if len(children) == 1 and children[0].is_dir():
        return children[0]
    return dir_path


def _install_bin_link_or_copy(src: Path, dst_bin: Path, method: str) -> None:
    """Place binary/symlink at dst_bin, using pkexec if destination requires root."""
    dst_dir = dst_bin.parent
    needs_root = str(dst_dir) == str(USR_LOCAL_BIN_DIR) or (
        dst_dir.exists() and not os.access(dst_dir, os.W_OK)
    )

    if not needs_root:
        dst_dir.mkdir(parents=True, exist_ok=True)
        if dst_bin.exists() or dst_bin.is_symlink():
            if src == dst_bin or (not dst_bin.is_symlink() and src.resolve() == dst_bin.resolve()):
                if method == "symlink":
                    raise ValueError("Source and destination bin path are identical; cannot symlink a file to itself.")
                os.chmod(dst_bin, 0o755)
                return
            dst_bin.unlink()
        if method == "symlink":
            os.symlink(src, dst_bin)
        elif method == "move":
            shutil.move(str(src), str(dst_bin))
            os.chmod(dst_bin, 0o755)
        else:
            shutil.copy2(src, dst_bin)
            os.chmod(dst_bin, 0o755)
        return

    # System bin (e.g. /usr/local/bin) via pkexec
    if method == "symlink":
        rc, out = _run_privileged(["ln", "-sfn", str(src), str(dst_bin)])
    else:
        rc, out = _run_privileged(["install", "-m", "0755", str(src), str(dst_bin)])
        if rc == 0 and method == "move" and src.exists():
            try:
                src.unlink()
            except OSError:
                pass
    if rc != 0:
        raise RuntimeError(f"Privileged bin install failed: {out}")


def _clean_desktop_value(value: str) -> str:
    """Strip line breaks and control characters from Freedesktop entry fields."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", value or "").strip()


def _slugify_name(raw: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip().lower()).strip("-") or "app"


def is_managed_icon_path(path: Path | str) -> bool:
    """Return True if path resolves inside ArchVault's managed user icons folder."""
    raw = str(path or "").strip()
    if not raw:
        return False
    try:
        return _is_path_within(Path(raw).expanduser().resolve(), LOCAL_ICONS_DIR.resolve())
    except OSError:
        return False


def _is_icon_file_ref(spec: str) -> bool:
    """Return True when icon specifier is a file path rather than a theme icon name."""
    if not spec:
        return False
    if "/" in spec or "\\" in spec or spec.startswith(("~", ".")):
        return True
    return Path(spec).suffix.lower() in ICON_EXTENSIONS


def _validate_icon_theme_name(name: str) -> str:
    cleaned = _clean_desktop_value(name)
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$", cleaned):
        raise ValueError(
            "Invalid icon name. Provide an image file path or a valid theme icon name (e.g. utilities-terminal)."
        )
    return cleaned


def _next_icon_dest(slug: str, ext: str, bin_path: str = "", db: Database | None = None) -> Path:
    candidate = LOCAL_ICONS_DIR / f"{slug}{ext}"
    if not candidate.exists():
        return candidate
    if db and bin_path:
        owners = [
            t for t in db.list_tracked_apps(include_removed=False)
            if t.get("icon") == str(candidate) and t.get("bin_path") != bin_path
        ]
        if not owners:
            return candidate
        digest = hashlib.sha256(bin_path.encode("utf-8")).hexdigest()[:6]
        return LOCAL_ICONS_DIR / f"{slug}-{digest}{ext}"
    return candidate


def install_icon_asset(
    icon_spec: str,
    app_slug: str,
    bin_path: str = "",
    db: Database | None = None,
) -> str:
    """Validate and install a custom icon file into ~/.local/share/icons/archvault, or validate a theme icon name."""
    cleaned = _clean_desktop_value(icon_spec)
    if not cleaned:
        return ""
    if not _is_icon_file_ref(cleaned):
        return _validate_icon_theme_name(cleaned)

    src = Path(cleaned).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Icon file not found: {src}")
    ext = src.suffix.lower()
    if ext not in ICON_EXTENSIONS:
        raise ValueError(
            f"Unsupported icon format '{ext}'. Supported formats: {', '.join(ICON_EXTENSIONS)}"
        )
    if src.stat().st_size > MAX_ICON_BYTES:
        raise ValueError("Icon file exceeds the 16 MiB size limit.")

    LOCAL_ICONS_DIR.mkdir(parents=True, exist_ok=True)
    if is_managed_icon_path(src):
        return str(src)

    slug = _slugify_name(app_slug)
    dest = _next_icon_dest(slug, ext, bin_path=bin_path, db=db)
    if src != dest.resolve():
        shutil.copy2(src, dest)
    os.chmod(dest, 0o644)
    return str(dest)


def _cleanup_unused_managed_icon(db: Database, icon_path: str, exclude_tracked_id: int | None = None) -> None:
    """Remove an ArchVault-managed icon file if no installed app or user .desktop references it."""
    if not is_managed_icon_path(icon_path):
        return
    try:
        resolved = Path(icon_path).expanduser().resolve()
    except OSError:
        return
    if not resolved.exists():
        return
    for t in db.list_tracked_apps(include_removed=False):
        if exclude_tracked_id is not None and t["id"] == exclude_tracked_id:
            continue
        other = (t.get("icon") or "").strip()
        if other and _is_icon_file_ref(other):
            try:
                if Path(other).expanduser().resolve() == resolved:
                    return
            except OSError:
                pass
    if LOCAL_APPS_DIR.is_dir():
        for dfile in LOCAL_APPS_DIR.glob("*.desktop"):
            try:
                cp = configparser.ConfigParser(interpolation=None)
                cp.read(dfile, encoding="utf-8")
                d_icon = cp.get("Desktop Entry", "Icon", fallback="").strip()
                if d_icon and _is_icon_file_ref(d_icon) and Path(d_icon).expanduser().resolve() == resolved:
                    return
            except Exception:
                continue
    try:
        resolved.unlink()
    except OSError:
        pass


def _read_kde_icon_theme() -> str:
    kdeglobals = Path.home() / ".config" / "kdeglobals"
    if not kdeglobals.is_file():
        return ""
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(kdeglobals, encoding="utf-8")
        return cp.get("Icons", "Theme", fallback="").strip()
    except Exception:
        return ""


def resolve_icon_asset(spec: str) -> tuple[Path, str, bool] | None:
    """Resolve an icon file path or Freedesktop theme icon name to (path, mimetype, is_gzipped)."""
    cleaned = _clean_desktop_value(spec)
    if not cleaned:
        return None

    if _is_icon_file_ref(cleaned):
        try:
            p = Path(cleaned).expanduser().resolve()
            if p.is_file() and p.suffix.lower() in _ICON_MIME_MAP and p.stat().st_size <= MAX_ICON_BYTES:
                ext = p.suffix.lower()
                return p, _ICON_MIME_MAP[ext], ext == ".svgz"
        except OSError:
            return None
        return None

    try:
        name = _validate_icon_theme_name(cleaned)
    except ValueError:
        return None

    bundled = Path(__file__).parent / "assets" / f"{name}.svg"
    if bundled.is_file():
        return bundled, "image/svg+xml", False

    if LOCAL_ICONS_DIR.is_dir():
        for ext in (".svg", ".png", ".webp", ".ico", ".jpg", ".jpeg", ".xpm", ".svgz"):
            cand = LOCAL_ICONS_DIR / f"{name}{ext}"
            if cand.is_file():
                return cand, _ICON_MIME_MAP[ext], ext == ".svgz"

    themes: list[str] = []
    for t in (_read_kde_icon_theme(), "hicolor", "breeze", "breeze-dark", "Adwaita", "Papirus"):
        if t and t not in themes:
            themes.append(t)

    icon_roots = [
        Path.home() / ".local" / "share" / "icons",
        Path.home() / ".icons",
        Path("/usr/share/icons"),
    ]
    subdirs = (
        "scalable/apps",
        "scalable",
        "256x256/apps",
        "128x128/apps",
        "64x64/apps",
        "48x48/apps",
        "32x32/apps",
        "apps/scalable",
        "apps/64",
        "apps/48",
        "apps/32",
        "scalable/categories",
        "scalable/actions",
        "scalable/places",
        "scalable/mimetypes",
        "categories/48",
        "actions/32",
        "mimetypes/48",
    )
    exts = (".svg", ".png", ".webp", ".ico", ".xpm")
    for root in icon_roots:
        if not root.is_dir():
            continue
        for theme in themes:
            tdir = root / theme
            if not tdir.is_dir():
                continue
            for sub in subdirs:
                sdir = tdir / sub
                if not sdir.is_dir():
                    continue
                for ext in exts:
                    cand = sdir / f"{name}{ext}"
                    if cand.is_file():
                        return cand, _ICON_MIME_MAP[ext], ext == ".svgz"

    for flat_dir in (Path("/usr/share/pixmaps"), Path.home() / ".local" / "share" / "icons"):
        if flat_dir.is_dir():
            for ext in exts:
                cand = flat_dir / f"{name}{ext}"
                if cand.is_file():
                    return cand, _ICON_MIME_MAP[ext], ext == ".svgz"
    return None


def get_theme_icon_suggestions() -> list[str]:
    """Return available curated Freedesktop theme icon names for UI suggestions."""
    available = [name for name in _THEME_ICON_SUGGESTIONS if resolve_icon_asset(name) is not None]
    if not available:
        return ["archvault", _DEFAULT_DESKTOP_ICON]
    if "archvault" not in available and resolve_icon_asset("archvault") is not None:
        available.append("archvault")
    return available


def discover_icons_in_path(root: Path, preferred_name: str = "") -> list[dict[str, Any]]:
    """Safely discover candidate app icon image files inside a directory."""
    if not root.is_dir():
        return []
    resolved_root = root.resolve()
    pref = _slugify_name(preferred_name) if preferred_name else ""
    candidates: list[dict[str, Any]] = []
    scanned = 0
    for cur_root, dirs, files in os.walk(resolved_root):
        cur_p = Path(cur_root)
        try:
            rel_parts = cur_p.relative_to(resolved_root).parts
        except ValueError:
            dirs[:] = []
            continue
        if len(rel_parts) >= 6:
            dirs[:] = []
        dirs[:] = [d for d in sorted(dirs) if d not in {".git", "node_modules", "__pycache__", "__MACOSX"}]

        for fname in sorted(files):
            scanned += 1
            if scanned > 4000:
                break
            fpath = cur_p / fname
            if fpath.is_symlink():
                continue
            ext = fpath.suffix.lower()
            if ext not in ICON_EXTENSIONS:
                continue
            try:
                size = fpath.stat().st_size
            except OSError:
                continue
            if size < 16 or size > MAX_ICON_BYTES:
                continue
            rel = str(fpath.relative_to(resolved_root))
            low = rel.lower()
            stem = fpath.stem.lower()
            score = 0
            if ext == ".svg":
                score += 35
            elif ext == ".png":
                score += 25
            elif ext in (".webp", ".ico"):
                score += 12
            if pref and (stem == pref or pref in stem):
                score += 40
            if any(tok in stem for tok in ("icon", "logo", "app")):
                score += 20
            if any(seg in f"/{low}" for seg in ("/icons/", "/pixmaps/", "/assets/", "/resources/")):
                score += 15
            if any(hint in low for hint in ("scalable", "512", "256", "128")):
                score += 12
            if any(bad in low for bad in ("favicon", "tray", "cursor", "spinner", "screenshot", "banner", "16x16", "test")):
                score -= 25
            candidates.append(
                {
                    "rel_path": rel,
                    "abs_path": str(fpath),
                    "name": fname,
                    "ext": ext,
                    "size_bytes": size,
                    "_score": score,
                }
            )
        if scanned > 4000:
            break

    candidates.sort(key=lambda c: (-c["_score"], len(c["rel_path"])))
    for c in candidates:
        c.pop("_score", None)
    return candidates[:12]


def _refresh_desktop_database() -> None:
    if LOCAL_APPS_DIR.is_dir() and shutil.which("update-desktop-database"):
        try:
            subprocess.run(
                ["update-desktop-database", str(LOCAL_APPS_DIR)],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except Exception:
            pass


def _update_desktop_entry_file(desktop_path: Path, updates: dict[str, str]) -> None:
    """Update keys inside [Desktop Entry] while preserving formatting, comments, and other sections."""
    lines = desktop_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    clean_updates = {k: _clean_desktop_value(v) for k, v in updates.items() if k}
    if not clean_updates:
        return

    out: list[str] = []
    in_entry = False
    written_keys: set[str] = set()
    entry_found = False

    def _flush_missing() -> None:
        for k, v in clean_updates.items():
            if k not in written_keys:
                if out and not out[-1].endswith("\n"):
                    out[-1] += "\n"
                out.append(f"{k}={v}\n")
                written_keys.add(k)

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_entry:
                _flush_missing()
                in_entry = False
            if stripped == "[Desktop Entry]":
                in_entry = True
                entry_found = True
            out.append(line)
            continue

        if in_entry and "=" in line and not stripped.startswith("#"):
            key_part = line.split("=", 1)[0].strip()
            if key_part in clean_updates:
                if key_part not in written_keys:
                    out.append(f"{key_part}={clean_updates[key_part]}\n")
                    written_keys.add(key_part)
                continue

        out.append(line)

    if in_entry:
        _flush_missing()
    elif not entry_found:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        out.append("[Desktop Entry]\n")
        _flush_missing()

    desktop_path.write_text("".join(out), encoding="utf-8")
    _refresh_desktop_database()


def _read_desktop_metadata(desktop_path: Path) -> dict[str, Any]:
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(desktop_path, encoding="utf-8")
        if "Desktop Entry" not in cp:
            return {}
        de = cp["Desktop Entry"]
        return {
            "desktop_file": str(desktop_path),
            "name": de.get("Name", desktop_path.stem),
            "exec": de.get("Exec", ""),
            "icon": de.get("Icon", ""),
            "terminal": de.get("Terminal", "").strip().lower() == "true",
        }
    except Exception:
        return {}


def _find_user_desktop_for_bin(bin_path: Path) -> Path | None:
    """Locate a user .desktop file in LOCAL_APPS_DIR that launches bin_path."""
    if not LOCAL_APPS_DIR.is_dir():
        return None
    bin_str = str(bin_path)
    try:
        resolved_str = str(bin_path.resolve())
    except OSError:
        resolved_str = bin_str
    exact_matches: list[Path] = []
    name_matches: list[Path] = []

    for dfile in sorted(LOCAL_APPS_DIR.glob("*.desktop")):
        meta = _read_desktop_metadata(dfile)
        exec_raw = meta.get("exec", "")
        if not exec_raw:
            continue
        try:
            first = shlex.split(exec_raw)[0]
        except ValueError:
            continue
        if first in (bin_str, resolved_str):
            exact_matches.append(dfile)
        elif Path(first).name == bin_path.name:
            name_matches.append(dfile)

    if exact_matches:
        archvault_exact = [p for p in exact_matches if p.name.startswith("archvault-")]
        return archvault_exact[0] if archvault_exact else exact_matches[0]
    if name_matches:
        archvault_named = [p for p in name_matches if p.name.startswith("archvault-")]
        return archvault_named[0] if archvault_named else name_matches[0]
    return None


def create_desktop_shortcut(
    app_name: str,
    exec_path: str,
    terminal: bool = False,
    categories: str = "Utility;",
    icon: str = _DEFAULT_DESKTOP_ICON,
    comment: str = "",
) -> Path:
    """Create a validated Freedesktop .desktop file in ~/.local/share/applications."""
    LOCAL_APPS_DIR.mkdir(parents=True, exist_ok=True)
    clean_name = _clean_desktop_value(app_name) or Path(exec_path).name or "App"
    clean_comment = _clean_desktop_value(comment) or clean_name
    clean_icon = _clean_desktop_value(icon) or _DEFAULT_DESKTOP_ICON
    clean_cats = _clean_desktop_value(categories) or "Utility;"
    slug = _slugify_name(clean_name)
    desktop_path = LOCAL_APPS_DIR / f"archvault-{slug}.desktop"
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={clean_name}\n"
        f"Comment={clean_comment}\n"
        f"Exec={shlex.quote(exec_path)}\n"
        f"Icon={clean_icon}\n"
        f"Terminal={'true' if terminal else 'false'}\n"
        f"Categories={clean_cats}\n"
    )
    desktop_path.write_text(content, encoding="utf-8")
    os.chmod(desktop_path, 0o755)
    _refresh_desktop_database()
    return desktop_path


def install_to_bin(
    db: Database,
    source_path: str,
    cmd_name: str,
    bin_dir: str | None = None,
    method: str = "copy",
    source_type: str = "local",
    source_url: str = "",
    sha256: str = "",
    version: str = "",
    app_name: str = "",
    create_desktop: bool = False,
    terminal_app: bool = False,
    opt_folder_name: str = "",
    extracted_root: str = "",
    icon: str = "",
) -> dict[str, Any]:
    """Install a local file, staged curl download, or archive bundle into bin folder."""
    cmd_clean = validate_cmd_name(cmd_name)
    src = Path(source_path).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source file does not exist: {src}")

    settings = db.get_settings()
    target_dir = Path(bin_dir or settings["default_bin_dir"]).expanduser().resolve()
    dst_bin = target_dir / cmd_clean
    display_name = app_name.strip() or cmd_clean

    # Validate icon specification early before modifying bin directories
    clean_icon_input = _clean_desktop_value(icon)
    if clean_icon_input:
        if _is_icon_file_ref(clean_icon_input):
            icon_src_check = Path(clean_icon_input).expanduser().resolve()
            if not icon_src_check.is_file():
                raise FileNotFoundError(f"Icon file not found: {icon_src_check}")
            if icon_src_check.suffix.lower() not in ICON_EXTENSIONS:
                raise ValueError(
                    f"Unsupported icon format '{icon_src_check.suffix}'. Supported formats: {', '.join(ICON_EXTENSIONS)}"
                )
            if icon_src_check.stat().st_size > MAX_ICON_BYTES:
                raise ValueError("Icon file exceeds the 16 MiB size limit.")
        else:
            _validate_icon_theme_name(clean_icon_input)

    # If user picked a single archive file directly in Put-in-Bin, unpack to staging first!
    if src.is_file() and _is_archive_name(src.name) and not extracted_root:
        stage_extract = STAGING_DIR / f"local-{uuid.uuid4().hex[:8]}"
        stage_extract.mkdir(parents=True, exist_ok=True)
        _safe_extract(src, stage_extract)
        cands = discover_executables_in_path(stage_extract)
        if not cands:
            raise ValueError("Archive extracted, but no executable files were found inside it.")
        src = Path(cands[0]["abs_path"]).resolve()
        extracted_root = str(stage_extract)
        method = "opt_symlink"

    opt_dir_path = ""
    actual_target = ""

    if method == "opt_symlink":
        LOCAL_OPT_DIR.mkdir(parents=True, exist_ok=True)
        folder_label = validate_cmd_name(opt_folder_name or display_name)
        dest_opt = LOCAL_OPT_DIR / folder_label
        if dest_opt.exists():
            shutil.rmtree(dest_opt)
        if extracted_root and Path(extracted_root).is_dir():
            bundle_root = _unwrap_single_root(Path(extracted_root).resolve())
            shutil.copytree(bundle_root, dest_opt, symlinks=True)
            rel_exec = src.relative_to(bundle_root)
            final_exec = dest_opt / rel_exec
        elif src.is_dir():
            shutil.copytree(src, dest_opt, symlinks=True)
            cands = discover_executables_in_path(dest_opt)
            if not cands:
                raise ValueError("Selected folder contains no executable files.")
            final_exec = Path(cands[0]["abs_path"])
        else:
            dest_opt.mkdir(parents=True, exist_ok=True)
            final_exec = dest_opt / src.name
            shutil.copy2(src, final_exec)
        os.chmod(final_exec, 0o755)
        _install_bin_link_or_copy(final_exec, dst_bin, "symlink")
        opt_dir_path = str(dest_opt)
        actual_target = str(final_exec)
        size_bytes = dir_size_bytes(dest_opt)
    else:
        if src.is_dir():
            raise ValueError("Selected path is a folder. Choose 'Install to ~/.local/opt + symlink' method.")
        kind = detect_file_kind(src)
        # Ensure executable permission on source if copying/symlinking
        if method in ("copy", "move", "symlink"):
            try:
                os.chmod(src, src.stat().st_mode | 0o755)
            except OSError:
                pass
        # If python/js file without shebang and user wants wrapper
        if method == "wrapper" or (kind in ("python-script", "js-script") and not _has_shebang(src)):
            runner = "python3" if kind == "python-script" else "node"
            tmp_wrapper = STAGING_DIR / f"wrap-{uuid.uuid4().hex[:8]}"
            tmp_wrapper.parent.mkdir(parents=True, exist_ok=True)
            tmp_wrapper.write_text(f"#!/usr/bin/env bash\nexec {runner} {shlex.quote(str(src))} \"$@\"\n", encoding="utf-8")
            os.chmod(tmp_wrapper, 0o755)
            _install_bin_link_or_copy(tmp_wrapper, dst_bin, "move")
            actual_target = str(src)
            size_bytes = src.stat().st_size
        else:
            _install_bin_link_or_copy(src, dst_bin, method)
            actual_target = str(src) if method == "symlink" else str(dst_bin)
            size_bytes = dir_size_bytes(dst_bin)

    installed_icon = (
        install_icon_asset(clean_icon_input, display_name, bin_path=str(dst_bin), db=db)
        if clean_icon_input
        else ""
    )

    desktop_path = ""
    if create_desktop:
        dp = create_desktop_shortcut(
            app_name=display_name,
            exec_path=str(dst_bin),
            terminal=terminal_app,
            icon=installed_icon or _DEFAULT_DESKTOP_ICON,
            comment=source_url or f"Installed via ArchVault ({method})",
        )
        desktop_path = str(dp)

    if not sha256 and Path(actual_target).is_file():
        sha256 = _file_sha256(Path(actual_target))

    tracked_id = db.add_tracked_app(
        {
            "name": display_name,
            "bin_name": cmd_clean,
            "source_type": source_type,
            "install_method": method,
            "source_url": source_url,
            "sha256": sha256,
            "version": version,
            "bin_path": str(dst_bin),
            "target_path": actual_target,
            "opt_dir": opt_dir_path,
            "desktop_file": desktop_path,
            "icon": installed_icon,
            "size_bytes": size_bytes,
        }
    )
    action = "curl_download" if source_type == "curl" else "bin_added"
    db.log_event(
        action=action,
        source=source_type,
        name=cmd_clean,
        version=version,
        size_bytes=size_bytes,
        details={
            "bin_path": str(dst_bin),
            "method": method,
            "source_url": source_url,
            "desktop_file": desktop_path,
            "icon": installed_icon,
        },
    )

    return {
        "tracked_id": tracked_id,
        "cmd_name": cmd_clean,
        "bin_path": str(dst_bin),
        "opt_dir": opt_dir_path,
        "desktop_file": desktop_path,
        "icon": installed_icon,
        "size_bytes": size_bytes,
    }


def _has_shebang(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(2) == b"#!"
    except OSError:
        return False


def inspect_bin_icon_context(db: Database, bin_path: str) -> dict[str, Any]:
    """Collect current icon, linked .desktop metadata, and discovered icon candidates for a bin entry."""
    p = Path(bin_path)
    if not p.exists() and not p.is_symlink():
        raise FileNotFoundError(f"Bin entry not found: {bin_path}")

    tracked = db.get_tracked_by_bin_path(str(p))
    desktop_path: Path | None = None
    if tracked and tracked.get("desktop_file"):
        cand = Path(tracked["desktop_file"])
        if cand.is_file():
            desktop_path = cand
    if desktop_path is None:
        desktop_path = _find_user_desktop_for_bin(p)

    desktop_meta = _read_desktop_metadata(desktop_path) if desktop_path else {}
    tracked_icon = (tracked.get("icon") or "").strip() if tracked else ""
    desktop_icon = (desktop_meta.get("icon") or "").strip()
    current_icon = tracked_icon or desktop_icon
    has_custom_icon = bool(current_icon and current_icon != _DEFAULT_DESKTOP_ICON)

    scan_dirs: list[Path] = []
    if tracked and tracked.get("opt_dir"):
        opt_p = Path(tracked["opt_dir"])
        if opt_p.is_dir():
            scan_dirs.append(opt_p)
    if p.is_symlink():
        try:
            resolved_parent = p.resolve().parent
            excluded = {
                LOCAL_BIN_DIR.resolve(),
                USR_LOCAL_BIN_DIR.resolve(),
                Path("/usr/bin"),
                Path("/bin"),
                Path.home().resolve(),
            }
            if resolved_parent not in excluded:
                app_root = resolved_parent.parent if resolved_parent.name == "bin" and resolved_parent.parent not in excluded else resolved_parent
                if app_root.is_dir() and app_root not in scan_dirs:
                    scan_dirs.append(app_root)
        except OSError:
            pass

    icon_candidates: list[dict[str, Any]] = []
    seen_cands: set[str] = set()
    for d in scan_dirs:
        for cand in discover_icons_in_path(d, preferred_name=p.name):
            if cand["abs_path"] not in seen_cands:
                seen_cands.add(cand["abs_path"])
                icon_candidates.append(cand)

    return {
        "bin_path": str(p),
        "bin_name": p.name,
        "app_name": desktop_meta.get("name") or (tracked.get("name") if tracked else p.name),
        "current_icon": current_icon,
        "has_custom_icon": has_custom_icon,
        "desktop_file": str(desktop_path) if desktop_path else "",
        "terminal_app": bool(desktop_meta.get("terminal", False)),
        "icon_candidates": icon_candidates[:12],
        "theme_suggestions": get_theme_icon_suggestions(),
    }


def set_bin_icon(
    db: Database,
    bin_path: str,
    icon: str = "",
    app_name: str = "",
    create_desktop: bool = True,
    terminal_app: bool | None = None,
    desktop_file: str = "",
) -> dict[str, Any]:
    """Set, update, or clear the icon (and optional .desktop shortcut) for an installed bin command."""
    p = Path(bin_path)
    if not p.exists() and not p.is_symlink():
        raise FileNotFoundError(f"Bin entry not found: {bin_path}")

    tracked = db.get_tracked_by_bin_path(str(p))
    old_icon = (tracked.get("icon") or "").strip() if tracked else ""

    target_desktop: Path | None = None
    if desktop_file.strip():
        cand = Path(desktop_file.strip()).expanduser()
        if cand.is_file() and _is_path_within(cand.resolve(), LOCAL_APPS_DIR.resolve()):
            target_desktop = cand
    if target_desktop is None and tracked and tracked.get("desktop_file"):
        cand = Path(tracked["desktop_file"])
        if cand.is_file() and _is_path_within(cand.resolve(), LOCAL_APPS_DIR.resolve()):
            target_desktop = cand
    if target_desktop is None:
        target_desktop = _find_user_desktop_for_bin(p)

    existing_meta = _read_desktop_metadata(target_desktop) if target_desktop else {}
    display_name = _clean_desktop_value(app_name) or existing_meta.get("name") or (tracked["name"] if tracked else p.name)

    cleaned_icon = _clean_desktop_value(icon)
    if cleaned_icon:
        final_icon = install_icon_asset(cleaned_icon, display_name or p.name, bin_path=str(p), db=db)
    else:
        final_icon = ""

    final_desktop_path = str(target_desktop) if target_desktop else ""
    if target_desktop is not None:
        if create_desktop or cleaned_icon == "":
            updates: dict[str, str] = {"Icon": final_icon or _DEFAULT_DESKTOP_ICON}
            if app_name.strip():
                updates["Name"] = display_name
            if terminal_app is not None:
                updates["Terminal"] = "true" if terminal_app else "false"
            _update_desktop_entry_file(target_desktop, updates)
    elif create_desktop and final_icon:
        dp = create_desktop_shortcut(
            app_name=display_name,
            exec_path=str(p),
            terminal=bool(terminal_app),
            icon=final_icon,
            comment=(tracked.get("source_url") if tracked else "") or f"Managed via ArchVault",
        )
        final_desktop_path = str(dp)

    if tracked:
        db_updates: dict[str, Any] = {"icon": final_icon}
        if final_desktop_path:
            db_updates["desktop_file"] = final_desktop_path
        if app_name.strip():
            db_updates["name"] = display_name
        db.update_tracked_app(tracked["id"], db_updates)
        tracked_id = tracked["id"]
    else:
        try:
            resolved_target = str(p.resolve())
        except OSError:
            resolved_target = str(p)
        tracked_id = db.add_tracked_app(
            {
                "name": display_name,
                "bin_name": p.name,
                "source_type": "local",
                "install_method": "existing",
                "bin_path": str(p),
                "target_path": resolved_target,
                "desktop_file": final_desktop_path,
                "icon": final_icon,
                "size_bytes": dir_size_bytes(p),
            }
        )

    if old_icon and old_icon != final_icon:
        _cleanup_unused_managed_icon(db, old_icon, exclude_tracked_id=tracked_id)

    db.log_event(
        action="bin_icon_updated",
        source="bin",
        name=p.name,
        details={
            "bin_path": str(p),
            "icon": final_icon,
            "desktop_file": final_desktop_path,
        },
    )

    msg = f"Updated icon for {p.name}" if final_icon else f"Cleared custom icon for {p.name}"
    if final_desktop_path and final_icon:
        msg += f" ({Path(final_desktop_path).name})"
    return {
        "ok": True,
        "icon": final_icon,
        "desktop_file": final_desktop_path,
        "message": msg,
    }


# ── General-purpose app icon (all sources) ──────────────────────────


def _locate_system_desktop_files(desktop_file_paths: list[str]) -> list[Path]:
    """Return existing system .desktop file Paths from a list of path strings."""
    result: list[Path] = []
    for df in desktop_file_paths:
        p = Path(df)
        if p.is_file():
            result.append(p)
    return result


def _create_user_desktop_override(system_desktop: Path, icon: str) -> Path:
    """Copy a system .desktop to the user dir with an icon override.

    Per the freedesktop spec, a .desktop file in ``~/.local/share/applications``
    with the same filename as one in ``/usr/share/applications`` overrides it.
    """
    LOCAL_APPS_DIR.mkdir(parents=True, exist_ok=True)
    user_copy = LOCAL_APPS_DIR / system_desktop.name
    if user_copy.exists():
        # Already have a user override – just update the icon key
        _update_desktop_entry_file(user_copy, {"Icon": icon})
    else:
        shutil.copy2(system_desktop, user_copy)
        os.chmod(user_copy, 0o644)
        _update_desktop_entry_file(user_copy, {"Icon": icon})
    _refresh_desktop_database()
    return user_copy


def inspect_app_icon_context(db: Database, app_id: str, item: dict[str, Any]) -> dict[str, Any]:
    """Collect current icon state, desktop files, and icon candidates for any inventory item."""
    details = item.get("details") or {}
    source = item.get("source", "")
    name = item.get("name", "")

    # Check DB for a stored custom icon override
    db_override = db.get_app_icon(app_id)
    stored_icon = (db_override.get("icon", "") if db_override else "").strip()
    stored_desktop = (db_override.get("desktop_file", "") if db_override else "").strip()

    # Gather desktop files from the item details
    desktop_files = details.get("desktop_files") or []
    if details.get("desktop_file"):
        desktop_files = [details["desktop_file"]] + [d for d in desktop_files if d != details["desktop_file"]]
    desktop_files = list(dict.fromkeys(desktop_files))  # dedupe, preserve order

    # Read icon from first available desktop file
    desktop_icon = ""
    primary_desktop = ""
    for df_str in desktop_files:
        p = Path(df_str)
        if p.is_file():
            meta = _read_desktop_metadata(p)
            df_icon = (meta.get("icon") or "").strip()
            if not primary_desktop:
                primary_desktop = df_str
            if df_icon and df_icon != _DEFAULT_DESKTOP_ICON and not desktop_icon:
                desktop_icon = df_icon

    # Effective icon: DB override > desktop icon > details.icon
    detail_icon = (details.get("icon") or "").strip()
    effective_icon = stored_icon or desktop_icon or detail_icon
    has_custom_icon = bool(effective_icon and effective_icon != _DEFAULT_DESKTOP_ICON)

    # For pacman/aur items with system .desktop files, check if user override exists
    user_override_desktop = ""
    system_desktop_for_override = ""
    if source in ("pacman", "aur") and desktop_files:
        for df_str in desktop_files:
            df_path = Path(df_str)
            if df_path.is_file() and str(df_path).startswith("/usr/share/applications/"):
                user_cand = LOCAL_APPS_DIR / df_path.name
                if user_cand.is_file():
                    user_override_desktop = str(user_cand)
                else:
                    system_desktop_for_override = df_str
                break

    # Discover icon candidates from bin/opt directories
    icon_candidates: list[dict[str, Any]] = []
    seen_cands: set[str] = set()

    if details.get("opt_dir") or details.get("path"):
        opt_path = Path(details.get("opt_dir") or details.get("path", ""))
        if opt_path.is_dir():
            for cand in discover_icons_in_path(opt_path, preferred_name=name):
                if cand["abs_path"] not in seen_cands:
                    seen_cands.add(cand["abs_path"])
                    icon_candidates.append(cand)

    if details.get("bin_path"):
        bp = Path(details["bin_path"])
        if bp.is_symlink():
            try:
                resolved_parent = bp.resolve().parent
                excluded = {LOCAL_BIN_DIR.resolve(), USR_LOCAL_BIN_DIR.resolve(), Path("/usr/bin"), Path("/bin"), Path.home().resolve()}
                if resolved_parent not in excluded:
                    app_root = resolved_parent.parent if resolved_parent.name == "bin" else resolved_parent
                    if app_root.is_dir():
                        for cand in discover_icons_in_path(app_root, preferred_name=name):
                            if cand["abs_path"] not in seen_cands:
                                seen_cands.add(cand["abs_path"])
                                icon_candidates.append(cand)
            except OSError:
                pass

    # For bin source items, also attempt inspect via existing bin icon logic
    can_create_desktop = bool(item.get("bins") or item.get("primary_exec_path") or details.get("bin_path"))

    return {
        "app_id": app_id,
        "app_name": (db_override.get("app_name") if db_override else "") or name,
        "source": source,
        "current_icon": effective_icon,
        "has_custom_icon": has_custom_icon,
        "desktop_files": desktop_files,
        "primary_desktop": stored_desktop or user_override_desktop or primary_desktop,
        "system_desktop_for_override": system_desktop_for_override,
        "can_create_desktop": can_create_desktop,
        "icon_candidates": icon_candidates[:12],
        "theme_suggestions": get_theme_icon_suggestions(),
    }


def set_app_icon(
    db: Database,
    app_id: str,
    item: dict[str, Any],
    icon: str = "",
    app_name: str = "",
    create_desktop: bool = True,
    terminal_app: bool | None = None,
) -> dict[str, Any]:
    """Set, update, or clear the icon for any installed app.

    For bin-source items, delegates to ``set_bin_icon``.
    For pacman/AUR items with system .desktop files, creates a user-local override.
    For other apps, stores the icon override in the ``app_icons`` table and
    optionally creates a user .desktop shortcut.
    """
    details = item.get("details") or {}
    source = item.get("source", "")
    name = item.get("name", "")

    # For bin-source items, delegate to the existing bin icon flow
    if source == "bin" and details.get("bin_path"):
        ctx = inspect_bin_icon_context(db, details["bin_path"])
        return set_bin_icon(
            db=db,
            bin_path=details["bin_path"],
            icon=icon,
            app_name=app_name,
            create_desktop=create_desktop,
            terminal_app=terminal_app,
            desktop_file=ctx.get("desktop_file", ""),
        )

    # Retrieve the previous DB override for cleanup
    old_db = db.get_app_icon(app_id)
    old_icon = (old_db.get("icon", "") if old_db else "").strip()

    # Resolve icon asset (copy into managed dir or validate theme name)
    cleaned_icon = _clean_desktop_value(icon)
    display_name = _clean_desktop_value(app_name) or name
    if cleaned_icon:
        final_icon = install_icon_asset(cleaned_icon, display_name or name, db=db)
    else:
        final_icon = ""

    # Handle .desktop file updates
    final_desktop_path = ""
    desktop_files = details.get("desktop_files") or []
    detail_desktop = details.get("desktop_file", "")
    if detail_desktop:
        desktop_files = [detail_desktop] + [d for d in desktop_files if d != detail_desktop]

    if final_icon and desktop_files:
        for df_str in desktop_files:
            df_path = Path(df_str)
            if not df_path.is_file():
                continue
            # System .desktop (pacman/AUR owned) → create user override
            if str(df_path).startswith("/usr/share/applications/"):
                user_dp = _create_user_desktop_override(df_path, final_icon)
                final_desktop_path = str(user_dp)
                break
            # User .desktop file → update directly if writable
            if _is_path_within(df_path.resolve(), LOCAL_APPS_DIR.resolve()):
                updates: dict[str, str] = {"Icon": final_icon}
                if app_name.strip():
                    updates["Name"] = display_name
                if terminal_app is not None:
                    updates["Terminal"] = "true" if terminal_app else "false"
                _update_desktop_entry_file(df_path, updates)
                final_desktop_path = str(df_path)
                break

    # If no .desktop was updated and user wants one created (for apps with executables)
    if not final_desktop_path and create_desktop and final_icon:
        exec_path = item.get("primary_exec_path") or ""
        if not exec_path and item.get("bins"):
            exec_path = item["bins"][0]
        if exec_path:
            dp = create_desktop_shortcut(
                app_name=display_name,
                exec_path=exec_path,
                terminal=bool(terminal_app),
                icon=final_icon,
                comment=f"Managed via ArchVault",
            )
            final_desktop_path = str(dp)

    # For clearing: if no icon and user override desktop exists, remove the override
    if not final_icon and old_db and old_db.get("desktop_file"):
        old_dp = Path(old_db["desktop_file"])
        if old_dp.is_file() and _is_path_within(old_dp.resolve(), LOCAL_APPS_DIR.resolve()):
            # Check if this is a user override of a system desktop
            system_dp = Path("/usr/share/applications") / old_dp.name
            if system_dp.is_file():
                # Remove the user override so the system one takes effect again
                old_dp.unlink(missing_ok=True)
                _refresh_desktop_database()
            else:
                # It's a user-created desktop — reset icon to default
                _update_desktop_entry_file(old_dp, {"Icon": _DEFAULT_DESKTOP_ICON})

    # Store / clear in the app_icons table
    if final_icon:
        db.set_app_icon(
            app_id=app_id,
            icon=final_icon,
            desktop_file=final_desktop_path,
            app_name=display_name,
            source=source,
        )
    else:
        db.remove_app_icon(app_id)

    # Cleanup old icon file if unused
    if old_icon and old_icon != final_icon:
        _cleanup_unused_managed_icon_general(db, old_icon)

    db.log_event(
        action="app_icon_updated",
        source=source,
        name=name,
        details={
            "app_id": app_id,
            "icon": final_icon,
            "desktop_file": final_desktop_path,
        },
    )

    msg = f"Updated icon for {name}" if final_icon else f"Cleared custom icon for {name}"
    if final_desktop_path and final_icon:
        msg += f" ({Path(final_desktop_path).name})"
    return {
        "ok": True,
        "icon": final_icon,
        "desktop_file": final_desktop_path,
        "message": msg,
    }


def _cleanup_unused_managed_icon_general(db: Database, icon_path: str) -> None:
    """Remove a managed icon file if no tracked app, app_icons entry, or user .desktop references it."""
    if not is_managed_icon_path(icon_path):
        return
    try:
        resolved = Path(icon_path).expanduser().resolve()
    except OSError:
        return
    if not resolved.exists():
        return
    # Check tracked_apps
    for t in db.list_tracked_apps(include_removed=False):
        other = (t.get("icon") or "").strip()
        if other and _is_icon_file_ref(other):
            try:
                if Path(other).expanduser().resolve() == resolved:
                    return
            except OSError:
                pass
    # Check app_icons table
    for entry in db.list_app_icons().values():
        other = (entry.get("icon") or "").strip()
        if other and _is_icon_file_ref(other):
            try:
                if Path(other).expanduser().resolve() == resolved:
                    return
            except OSError:
                pass
    # Check user .desktop files
    if LOCAL_APPS_DIR.is_dir():
        for dfile in LOCAL_APPS_DIR.glob("*.desktop"):
            try:
                cp = configparser.ConfigParser(interpolation=None)
                cp.read(dfile, encoding="utf-8")
                d_icon = cp.get("Desktop Entry", "Icon", fallback="").strip()
                if d_icon and _is_icon_file_ref(d_icon) and Path(d_icon).expanduser().resolve() == resolved:
                    return
            except Exception:
                continue
    try:
        resolved.unlink()
    except OSError:
        pass


def manage_bin_action(
    db: Database,
    bin_path: str,
    action: str,
    new_name: str = "",
    target_bin_dir: str = "",
    create_desktop: bool = False,
    icon: str = "",
    app_name: str = "",
    terminal_app: bool | None = None,
    desktop_file: str = "",
) -> dict[str, Any]:
    """Perform quick operations on an existing bin entry (rename, move_to_bin, chmod, make_desktop, set_icon)."""
    p = Path(bin_path)
    if not p.exists() and not p.is_symlink():
        raise FileNotFoundError(f"Bin entry not found: {bin_path}")

    tracked = db.get_tracked_by_bin_path(str(p))

    if action == "chmod":
        if str(p.parent) == str(USR_LOCAL_BIN_DIR) or not os.access(p, os.W_OK):
            rc, out = _run_privileged(["chmod", "+x", str(p)])
            if rc != 0:
                raise RuntimeError(out)
        else:
            os.chmod(p, p.stat().st_mode | 0o755)
        return {"ok": True, "message": f"Marked {p.name} as executable (+x)."}

    if action == "make_desktop":
        display_name = _clean_desktop_value(app_name) or (tracked.get("name") if tracked else "") or p.name
        chosen_icon = _clean_desktop_value(icon) or (tracked.get("icon") or "").strip() if tracked else _clean_desktop_value(icon)
        resolved_icon = install_icon_asset(chosen_icon, display_name, bin_path=str(p), db=db) if chosen_icon else ""
        dp = create_desktop_shortcut(
            app_name=display_name,
            exec_path=str(p),
            terminal=bool(terminal_app),
            icon=resolved_icon or _DEFAULT_DESKTOP_ICON,
        )
        if tracked:
            updates: dict[str, Any] = {"desktop_file": str(dp)}
            if resolved_icon:
                updates["icon"] = resolved_icon
            db.update_tracked_app(tracked["id"], updates)
        elif resolved_icon:
            db.add_tracked_app(
                {
                    "name": display_name,
                    "bin_name": p.name,
                    "source_type": "local",
                    "install_method": "existing",
                    "bin_path": str(p),
                    "target_path": str(p.resolve()) if p.exists() else str(p),
                    "desktop_file": str(dp),
                    "icon": resolved_icon,
                    "size_bytes": dir_size_bytes(p),
                }
            )
        return {"ok": True, "desktop_file": str(dp), "icon": resolved_icon, "message": f"Created launcher {dp.name}"}

    if action == "set_icon":
        return set_bin_icon(
            db=db,
            bin_path=str(p),
            icon=icon,
            app_name=app_name,
            create_desktop=create_desktop,
            terminal_app=terminal_app,
            desktop_file=desktop_file,
        )

    if action == "rename":
        clean = validate_cmd_name(new_name)
        dst = p.parent / clean
        if dst.exists() or dst.is_symlink():
            raise FileExistsError(f"Command {clean} already exists in {p.parent}")
        if str(p.parent) == str(USR_LOCAL_BIN_DIR) or not os.access(p.parent, os.W_OK):
            rc, out = _run_privileged(["mv", str(p), str(dst)])
            if rc != 0:
                raise RuntimeError(out)
        else:
            p.rename(dst)
        if tracked:
            db.update_tracked_app(tracked["id"], {"bin_name": clean, "bin_path": str(dst)})
            df_raw = tracked.get("desktop_file") or ""
            if df_raw and Path(df_raw).is_file() and _is_path_within(Path(df_raw).resolve(), LOCAL_APPS_DIR.resolve()):
                _update_desktop_entry_file(Path(df_raw), {"Exec": shlex.quote(str(dst))})
        return {"ok": True, "new_path": str(dst), "message": f"Renamed to {clean}"}

    if action == "move_to_bin":
        dst_dir = Path(target_bin_dir or str(LOCAL_BIN_DIR)).expanduser().resolve()
        dst = dst_dir / (validate_cmd_name(new_name) if new_name else p.name)
        _install_bin_link_or_copy(p, dst, "symlink" if dst_dir == LOCAL_BIN_DIR else "copy")
        return {"ok": True, "new_path": str(dst), "message": f"Exposed in {dst}"}

    raise ValueError(f"Unknown bin action: {action}")


def _resolve_tool_bin(tool: str, *fallbacks: Path) -> str | None:
    """Locate a CLI tool on PATH or in known user toolchain fallback paths."""
    found = shutil.which(tool)
    if found:
        return found
    for fb in fallbacks:
        if fb.is_file() and os.access(fb, os.X_OK):
            return str(fb)
    return None


def _is_path_within(candidate: Path, parent: Path) -> bool:
    """Return True if candidate equals parent or is located inside parent."""
    try:
        cand_res = candidate.resolve(strict=False)
        parent_res = parent.resolve(strict=False)
        return cand_res == parent_res or cand_res.is_relative_to(parent_res)
    except OSError:
        return False


def _find_symlinks_into(bin_dir: Path, target: Path) -> list[Path]:
    """Find symlinks in bin_dir that point to or inside target."""
    if not bin_dir.is_dir():
        return []
    matches: list[Path] = []
    target_str = str(target)
    for entry in sorted(bin_dir.iterdir()):
        if not entry.is_symlink():
            continue
        try:
            raw_link = os.readlink(entry)
            raw_target = Path(raw_link)
            if not raw_target.is_absolute():
                raw_target = entry.parent / raw_target
            if (
                str(raw_target) == target_str
                or _is_path_within(raw_target, target)
                or _is_path_within(entry, target)
            ):
                matches.append(entry)
        except OSError:
            continue
    return matches


def _npm_global_needs_root(npm_bin: str) -> bool:
    """Check whether global npm uninstall requires privilege escalation."""
    try:
        res = subprocess.run([npm_bin, "prefix", "-g"], capture_output=True, text=True, check=False, timeout=5)
        if res.returncode == 0 and res.stdout.strip():
            prefix = Path(res.stdout.strip())
            mod_dir = prefix / "lib" / "node_modules"
            check_dir = mod_dir if mod_dir.exists() else prefix
            return check_dir.exists() and not os.access(check_dir, os.W_OK)
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def _dedupe_paths(paths: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for p in paths:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _uninstall_venv_tool(
    job: Job,
    tool_cli: str,
    fallbacks: tuple[Path, ...],
    uninstall_args: list[str],
    env_dir: Path,
    trash: bool,
) -> None:
    """Uninstall a uv/pipx tool via CLI, falling back to direct venv/symlink cleanup."""
    cli_bin = _resolve_tool_bin(tool_cli, *fallbacks)
    ran_ok = False
    rc = 0
    if cli_bin:
        rc = _stream_subprocess([cli_bin, *uninstall_args], job.push_log)
        ran_ok = rc == 0 and not env_dir.exists()
    if ran_ok:
        return
    if env_dir.is_dir() or env_dir.is_symlink():
        reason = f"{tool_cli} CLI not found" if not cli_bin else f"{tool_cli} CLI failed (code {rc})"
        job.push_log(f"{reason}; cleaning environment and bin symlinks directly...")
        for link in _find_symlinks_into(LOCAL_BIN_DIR, env_dir):
            _remove_path(link, trash=False, log_fn=job.push_log)
        _remove_path(env_dir, trash=trash, log_fn=job.push_log)
        return
    if not cli_bin:
        raise RuntimeError(f"{tool_cli} CLI not found and {env_dir} does not exist")
    raise RuntimeError(f"{tool_cli} uninstall failed (code {rc})")


def preview_uninstall(db: Database, source: str, item_id: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compute dry-run uninstall impact before modifying the system."""
    extra = extra or {}
    name = item_id.split(":", 1)[1] if ":" in item_id else item_id

    if source in ("pacman", "aur"):
        if not name or name.startswith("-"):
            raise ValueError(f"Invalid package name: {name!r}")
        cascade = bool(extra.get("cascade"))
        print_flags = "-Rcsp" if cascade else "-Rsp"
        exec_flags = "-Rcns" if cascade else "-Rns"
        env = dict(os.environ, LC_ALL="C")
        res = subprocess.run(
            ["pacman", print_flags, "--print-format", "%n|%v|%s", "--", name],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        affected: list[dict[str, Any]] = []
        blocked_reasons: list[str] = []
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split("|")
                if len(parts) == 3:
                    affected.append({"name": parts[0], "version": parts[1], "size_bytes": int(parts[2] or 0)})
        else:
            blocked_reasons = [l.strip() for l in (res.stderr or res.stdout).splitlines() if l.strip()]

        blocked_text = "\n".join(blocked_reasons).lower()
        dep_blocked = "could not satisfy dependencies" in blocked_text or "breaks dependency" in blocked_text
        is_critical = name in _CRITICAL_PACKAGES or any(a["name"] in _CRITICAL_PACKAGES for a in affected)
        return {
            "source": source,
            "name": name,
            "is_critical": is_critical,
            "blocked": bool(blocked_reasons),
            "blocked_reasons": blocked_reasons,
            "affected_packages": affected,
            "total_freed_bytes": sum(a["size_bytes"] for a in affected),
            "command_preview": f"pkexec pacman {exec_flags} --noconfirm {shlex.quote(name)}",
            "supports_cascade": bool(dep_blocked or cascade),
            "cascade": cascade,
        }

    if source == "flatpak":
        inst = extra.get("installation")
        scope_flag = "--user " if inst == "user" else ("--system " if inst == "system" else "")
        return {
            "source": source,
            "name": name,
            "installation": inst if inst in ("user", "system") else "",
            "command_preview": f"flatpak uninstall --noninteractive -y {scope_flag}{shlex.quote(name)}".strip(),
            "supports_delete_data": True,
        }

    if source == "cargo":
        if item_id.startswith("cargo-bin:"):
            p = Path.home() / ".cargo" / "bin" / name
            paths = _dedupe_paths([str(p), *[str(l) for l in _find_symlinks_into(LOCAL_BIN_DIR, p)]])
            return {
                "source": source,
                "name": name,
                "paths": paths,
                "supports_trash": True,
                "command_preview": f"Remove {', '.join(paths)}",
            }
        return {"source": source, "name": name, "command_preview": f"cargo uninstall {shlex.quote(name)}"}

    if source == "uv":
        tool_dir = Path.home() / ".local" / "share" / "uv" / "tools" / name
        uv_bin = _resolve_tool_bin("uv", LOCAL_BIN_DIR / "uv", Path.home() / ".cargo" / "bin" / "uv")
        if uv_bin:
            return {
                "source": source,
                "name": name,
                "paths": [str(tool_dir)] if tool_dir.exists() else [],
                "command_preview": f"uv tool uninstall {shlex.quote(name)}",
            }
        paths = _dedupe_paths([str(tool_dir), *[str(l) for l in _find_symlinks_into(LOCAL_BIN_DIR, tool_dir)]])
        return {
            "source": source,
            "name": name,
            "paths": paths,
            "supports_trash": True,
            "command_preview": f"Remove {', '.join(paths)} (uv CLI not installed)",
        }

    if source == "pipx":
        venv_dir = Path.home() / ".local" / "share" / "pipx" / "venvs" / name
        pipx_bin = _resolve_tool_bin("pipx", LOCAL_BIN_DIR / "pipx")
        if pipx_bin:
            return {
                "source": source,
                "name": name,
                "paths": [str(venv_dir)] if venv_dir.exists() else [],
                "command_preview": f"pipx uninstall {shlex.quote(name)}",
            }
        paths = _dedupe_paths([str(venv_dir), *[str(l) for l in _find_symlinks_into(LOCAL_BIN_DIR, venv_dir)]])
        return {
            "source": source,
            "name": name,
            "paths": paths,
            "supports_trash": True,
            "command_preview": f"Remove {', '.join(paths)} (pipx CLI not installed)",
        }

    if source == "npm":
        npm_bin = _resolve_tool_bin("npm")
        prefix = "pkexec " if (npm_bin and _npm_global_needs_root(npm_bin)) else ""
        return {"source": source, "name": name, "command_preview": f"{prefix}npm uninstall -g {shlex.quote(name)}"}

    if source == "go":
        p = Path.home() / "go" / "bin" / name
        paths = _dedupe_paths([str(p), *[str(l) for l in _find_symlinks_into(LOCAL_BIN_DIR, p)]])
        return {
            "source": source,
            "name": name,
            "paths": paths,
            "supports_trash": True,
            "command_preview": f"Move {', '.join(paths)} to Trash",
        }

    if source in ("bin", "opt", "desktop"):
        target = Path(name)
        if source == "desktop" and not target.is_absolute():
            target = LOCAL_APPS_DIR / name
        paths = [str(target)]
        tracked: dict[str, Any] | None = None
        if source == "bin":
            tracked = db.get_tracked_by_bin_path(str(target))
            if tracked:
                if tracked.get("opt_dir"):
                    paths.append(tracked["opt_dir"])
                if tracked.get("desktop_file"):
                    paths.append(tracked["desktop_file"])
        elif source == "opt":
            tracked = db.get_tracked_by_opt_dir(str(target))
            if tracked:
                if tracked.get("bin_path"):
                    paths.append(tracked["bin_path"])
                if tracked.get("desktop_file"):
                    paths.append(tracked["desktop_file"])
            for link in _find_symlinks_into(LOCAL_BIN_DIR, target):
                paths.append(str(link))
        else:
            tracked = db.get_tracked_by_desktop_file(str(target))
        if source in ("bin", "opt") and tracked and _should_remove_managed_icon(db, tracked.get("icon", ""), tracked["id"]):
            paths.append(tracked["icon"])
        paths = _dedupe_paths(paths)
        return {
            "source": source,
            "name": target.name,
            "paths": paths,
            "tracked": tracked,
            "supports_trash": True,
            "command_preview": f"Remove {', '.join(paths)}",
        }

    raise ValueError(f"Unsupported uninstall source: {source}")


def _should_remove_managed_icon(db: Database, icon_str: str, exclude_id: int) -> bool:
    if not icon_str or not is_managed_icon_path(icon_str):
        return False
    icon_p = Path(icon_str)
    if not icon_p.exists() and not icon_p.is_symlink():
        return False
    try:
        resolved = icon_p.resolve()
    except OSError:
        return False
    for t in db.list_tracked_apps(include_removed=False):
        if t["id"] == exclude_id:
            continue
        other = (t.get("icon") or "").strip()
        if other and _is_icon_file_ref(other):
            try:
                if Path(other).expanduser().resolve() == resolved:
                    return False
            except OSError:
                pass
    return True


def execute_uninstall_job(
    job: Job,
    db: Database,
    source: str,
    item_id: str,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute uninstallation for any source and record event in SQLite."""
    options = options or {}
    name = item_id.split(":", 1)[1] if ":" in item_id else item_id
    trash = bool(options.get("trash", db.get_settings().get("trash_on_remove", True)))
    job.push_log(f"Starting uninstall for {source}: {name}", progress=10)

    if source in ("pacman", "aur"):
        if not name or name.startswith("-"):
            raise ValueError(f"Invalid package name: {name!r}")
        flags = "-Rcns" if options.get("cascade") else "-Rns"
        rc, out = _run_privileged(["pacman", flags, "--noconfirm", "--", name], log_fn=job.push_log)
        if rc != 0:
            if rc in (126, 127) and ("dismissed" in out.lower() or "authorization" in out.lower() or not out.strip()):
                raise RuntimeError(f"Authentication cancelled or failed (pkexec exit {rc})")
            err_lines = [ln.strip() for ln in out.splitlines() if ln.strip().lower().startswith("error:")]
            raise RuntimeError(err_lines[-1] if err_lines else f"pacman exited with code {rc}")
        db.log_event("removed", source, name, details={"flags": flags})
        return {"removed": name, "source": source}

    if source == "flatpak":
        flatpak_bin = _resolve_tool_bin("flatpak")
        if not flatpak_bin:
            raise RuntimeError("flatpak CLI not found")
        cmd = [flatpak_bin, "uninstall", "--noninteractive", "-y"]
        inst = options.get("installation")
        if inst == "user":
            cmd.append("--user")
        elif inst == "system":
            cmd.append("--system")
        if options.get("delete_data"):
            cmd.append("--delete-data")
        cmd.append(name)
        rc = _stream_subprocess(cmd, job.push_log)
        if rc != 0:
            raise RuntimeError(f"flatpak uninstall failed (code {rc})")
        db.log_event(
            "removed",
            "flatpak",
            name,
            details={"installation": inst or "", "delete_data": bool(options.get("delete_data"))},
        )
        return {"removed": name, "source": "flatpak"}

    if source == "cargo":
        if item_id.startswith("cargo-bin:"):
            p = Path.home() / ".cargo" / "bin" / name
            for link in _find_symlinks_into(LOCAL_BIN_DIR, p):
                _remove_path(link, trash=False, log_fn=job.push_log)
            _remove_path(p, trash=trash, log_fn=job.push_log)
        else:
            cargo_bin = _resolve_tool_bin("cargo", Path.home() / ".cargo" / "bin" / "cargo")
            if not cargo_bin:
                raise RuntimeError("cargo CLI not found")
            rc = _stream_subprocess([cargo_bin, "uninstall", name], job.push_log)
            if rc != 0:
                raise RuntimeError(f"cargo uninstall failed (code {rc})")
        db.log_event("removed", "cargo", name)
        return {"removed": name, "source": "cargo"}

    if source == "uv":
        tool_dir = Path.home() / ".local" / "share" / "uv" / "tools" / name
        _uninstall_venv_tool(
            job,
            tool_cli="uv",
            fallbacks=(LOCAL_BIN_DIR / "uv", Path.home() / ".cargo" / "bin" / "uv"),
            uninstall_args=["tool", "uninstall", name],
            env_dir=tool_dir,
            trash=trash,
        )
        db.log_event("removed", "uv", name)
        return {"removed": name, "source": "uv"}

    if source == "pipx":
        venv_dir = Path.home() / ".local" / "share" / "pipx" / "venvs" / name
        _uninstall_venv_tool(
            job,
            tool_cli="pipx",
            fallbacks=(LOCAL_BIN_DIR / "pipx",),
            uninstall_args=["uninstall", name],
            env_dir=venv_dir,
            trash=trash,
        )
        db.log_event("removed", "pipx", name)
        return {"removed": name, "source": "pipx"}

    if source == "npm":
        npm_bin = _resolve_tool_bin("npm")
        if not npm_bin:
            raise RuntimeError("npm CLI not found")
        if _npm_global_needs_root(npm_bin):
            rc, _ = _run_privileged([npm_bin, "uninstall", "-g", name], log_fn=job.push_log)
        else:
            rc = _stream_subprocess([npm_bin, "uninstall", "-g", name], job.push_log)
        if rc != 0:
            raise RuntimeError(f"npm uninstall failed (code {rc})")
        db.log_event("removed", "npm", name)
        return {"removed": name, "source": "npm"}

    if source == "go":
        p = Path.home() / "go" / "bin" / name
        for link in _find_symlinks_into(LOCAL_BIN_DIR, p):
            _remove_path(link, trash=False, log_fn=job.push_log)
        _remove_path(p, trash=trash, log_fn=job.push_log)
        db.log_event("removed", "go", name)
        return {"removed": name, "source": "go"}

    if source in ("bin", "opt", "desktop"):
        target = Path(name)
        if source == "desktop" and not target.is_absolute():
            target = LOCAL_APPS_DIR / name

        if source == "bin":
            tracked = db.get_tracked_by_bin_path(str(target))
            _remove_path(target, trash=trash, log_fn=job.push_log)
            if tracked:
                if options.get("remove_opt", True) and tracked.get("opt_dir"):
                    opt_p = Path(tracked["opt_dir"])
                    if opt_p.exists() or opt_p.is_symlink():
                        _remove_path(opt_p, trash=trash, log_fn=job.push_log)
                if options.get("remove_desktop", True) and tracked.get("desktop_file"):
                    dp = Path(tracked["desktop_file"])
                    if dp.exists() or dp.is_symlink():
                        _remove_path(dp, trash=trash, log_fn=job.push_log)
                if options.get("remove_icon", True) and _should_remove_managed_icon(db, tracked.get("icon", ""), tracked["id"]):
                    icon_p = Path(tracked["icon"])
                    if icon_p.exists() or icon_p.is_symlink():
                        _remove_path(icon_p, trash=trash, log_fn=job.push_log)
                db.mark_tracked_uninstalled(tracked["id"])
        elif source == "opt":
            tracked = db.get_tracked_by_opt_dir(str(target))
            for link in _find_symlinks_into(LOCAL_BIN_DIR, target):
                _remove_path(link, trash=False, log_fn=job.push_log)
            _remove_path(target, trash=trash, log_fn=job.push_log)
            if tracked:
                if tracked.get("bin_path"):
                    bp = Path(tracked["bin_path"])
                    if bp.exists() or bp.is_symlink():
                        _remove_path(bp, trash=trash, log_fn=job.push_log)
                if options.get("remove_desktop", True) and tracked.get("desktop_file"):
                    dp = Path(tracked["desktop_file"])
                    if dp.exists() or dp.is_symlink():
                        _remove_path(dp, trash=trash, log_fn=job.push_log)
                if options.get("remove_icon", True) and _should_remove_managed_icon(db, tracked.get("icon", ""), tracked["id"]):
                    icon_p = Path(tracked["icon"])
                    if icon_p.exists() or icon_p.is_symlink():
                        _remove_path(icon_p, trash=trash, log_fn=job.push_log)
                db.mark_tracked_uninstalled(tracked["id"])
        else:
            tracked = db.get_tracked_by_desktop_file(str(target))
            _remove_path(target, trash=trash, log_fn=job.push_log)
            if tracked:
                db.update_tracked_app(tracked["id"], {"desktop_file": ""})

        db.log_event(
            "bin_removed" if source == "bin" else "removed",
            source,
            target.name,
            details={"path": str(target), "trash": trash},
        )
        return {"removed": str(target), "source": source}

    raise ValueError(f"Unsupported uninstall source: {source}")


def _remove_path(path: Path, trash: bool, log_fn: Callable[[str], None]) -> None:
    if not path.exists() and not path.is_symlink():
        return
    needs_root = str(path.parent) == str(USR_LOCAL_BIN_DIR) or (
        path.parent.exists() and not os.access(path.parent, os.W_OK)
    )
    if needs_root:
        rc, out = _run_privileged(["rm", "-rf", str(path)], log_fn=log_fn)
        if rc != 0:
            raise RuntimeError(f"Failed removing {path}: {out}")
        return
    if trash and not path.is_symlink():
        dest = move_to_trash(path)
        log_fn(f"Moved {path} -> Trash ({dest})")
    else:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
        log_fn(f"Removed {path}")


def clean_pacman_orphans_job(job: Job, db: Database) -> dict[str, Any]:
    """Remove all Pacman orphan packages (`pacman -Qdtq`)."""
    res = subprocess.run(["pacman", "-Qdtq"], capture_output=True, text=True, check=False)
    orphans = [x.strip() for x in res.stdout.splitlines() if x.strip()]
    if not orphans:
        job.push_log("No orphan packages found.")
        return {"removed": []}
    job.push_log(f"Found {len(orphans)} orphan package(s): {', '.join(orphans)}")
    rc, _ = _run_privileged(["pacman", "-Rns", "--noconfirm", *orphans], log_fn=job.push_log)
    if rc != 0:
        raise RuntimeError(f"Failed removing orphans (exit {rc})")
    for pkg in orphans:
        db.log_event("removed", "pacman", pkg, details={"reason": "orphan_cleanup"})
    return {"removed": orphans}


def search_pacman_aur_packages(query: str) -> list[dict[str, Any]]:
    """Search official repos + AUR using yay -Ss (or pacman -Ss fallback)."""
    q = query.strip()
    if len(q) < 2:
        return []
    tool = "yay" if shutil.which("yay") else "pacman"
    res = subprocess.run(
        [tool, "-Ss", q],
        env=dict(os.environ, LC_ALL="C"),
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    results: list[dict[str, Any]] = []
    lines = res.stdout.splitlines()
    i = 0
    while i < len(lines):
        header = lines[i]
        if not header.startswith(" ") and "/" in header:
            desc = lines[i + 1].strip() if i + 1 < len(lines) and lines[i + 1].startswith(" ") else ""
            # Example: extra/ripgrep 16.0.0-1 (1.7 MiB 5.1 MiB) [Installed]
            m = re.match(r"^([^/]+)/(\S+)\s+(\S+)(.*)$", header)
            if m:
                repo, name, ver, rest = m.groups()
                results.append(
                    {
                        "repo": repo,
                        "name": name,
                        "version": ver,
                        "installed": "[Installed" in rest,
                        "description": desc,
                    }
                )
            i += 2
        else:
            i += 1
    return results[:60]


def install_pacman_aur_job(job: Job, db: Database, pkg_name: str, repo: str = "") -> dict[str, Any]:
    """Install a Pacman or AUR package cleanly via pkexec pacman or yay --sudo pkexec."""
    clean = pkg_name.strip()
    if not clean or not re.match(r"^[a-zA-Z0-9@._+-]+$", clean) or clean.startswith("-"):
        raise ValueError("Invalid Arch package name.")
    if repo and repo != "aur":
        rc, _ = _run_privileged(["pacman", "-S", "--needed", "--noconfirm", clean], log_fn=job.push_log)
        src = "pacman"
    elif shutil.which("yay"):
        rc = _stream_subprocess(
            ["yay", "--sudo", "pkexec", "-S", "--needed", "--noconfirm", clean],
            job.push_log,
        )
        src = "aur"
    else:
        rc, _ = _run_privileged(["pacman", "-S", "--needed", "--noconfirm", clean], log_fn=job.push_log)
        src = "pacman"
    if rc != 0:
        raise RuntimeError(f"Package install failed with exit code {rc}")
    db.log_event("installed", src, clean, details={"repo": repo or src})
    return {"installed": clean, "source": src}

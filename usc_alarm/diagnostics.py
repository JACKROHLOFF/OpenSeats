"""Host diagnostics and a sandboxed file browser for the Root portal.

Reads only public /proc and filesystem metadata. Never opens secret files
(secret_key, smtp_password, .env) for download or preview.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import heapq

from usc_alarm import updater

# Filenames that must never be downloaded, previewed, or overwritten via UI.
SECRET_NAMES = frozenset({
    "secret_key",
    "smtp_password",
    ".env",
    ".env.local",
    ".env.production",
})

SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")

# Directories the browser will not enter or list into.
BLOCKED_DIR_NAMES = frozenset({
    ".git",
    "__pycache__",
})

MAX_BROWSER_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_LIST_ENTRIES = 500


@dataclass
class ProcessSnapshot:
    pid: int
    name: str
    rss_bytes: int
    cmd: str = ""
    is_self: bool = False


@dataclass
class MemoryInfo:
    total_bytes: int | None = None
    available_bytes: int | None = None
    free_bytes: int | None = None
    used_bytes: int | None = None
    buffers_bytes: int | None = None
    cached_bytes: int | None = None
    sreclaimable_bytes: int | None = None
    active_bytes: int | None = None
    inactive_bytes: int | None = None
    dirty_bytes: int | None = None
    writeback_bytes: int | None = None
    mapped_bytes: int | None = None
    shmem_bytes: int | None = None
    commit_limit_bytes: int | None = None
    committed_as_bytes: int | None = None
    swap_total_bytes: int | None = None
    swap_free_bytes: int | None = None
    swap_used_bytes: int | None = None
    swap_cached_bytes: int | None = None
    process_rss_bytes: int | None = None
    process_rss_peak_bytes: int | None = None
    process_vms_bytes: int | None = None
    process_pid: int | None = None
    process_threads: int | None = None
    process_fds: int | None = None
    cgroup_limit_bytes: int | None = None
    cgroup_usage_bytes: int | None = None
    cgroup_percent: float | None = None
    percent_used: float | None = None
    percent_available: float | None = None
    pressure_some_avg10: float | None = None
    pressure_full_avg10: float | None = None
    drop_caches_writable: bool = False
    top_processes: list[ProcessSnapshot] = field(default_factory=list)
    source: str = "unavailable"


@dataclass
class DiskInfo:
    path: str
    total_bytes: int | None = None
    used_bytes: int | None = None
    free_bytes: int | None = None
    percent_used: float | None = None
    label: str = ""


@dataclass
class HostDiagnostics:
    memory: MemoryInfo = field(default_factory=MemoryInfo)
    disks: list[DiskInfo] = field(default_factory=list)
    load_1: float | None = None
    load_5: float | None = None
    load_15: float | None = None
    cpu_count: int | None = None
    host_uptime_seconds: float | None = None
    hostname: str | None = None
    platform: str | None = None
    e2_micro_hints: list[str] = field(default_factory=list)


@dataclass
class FileEntry:
    name: str
    rel_path: str
    is_dir: bool
    size_bytes: int | None
    modified_at: str | None
    protected: bool = False
    writable: bool = False


@dataclass
class BrowserListing:
    root: str
    rel_path: str
    abs_path: str
    parent_rel: str | None
    crumbs: list[tuple[str, str]]  # (label, rel_path)
    entries: list[FileEntry]
    error: str | None = None
    can_upload: bool = False


def format_bytes(n: int | None) -> str:
    if n is None:
        return "—"
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(max(0, n))
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{n} B"


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def _read_proc_meminfo() -> dict[str, int]:
    path = Path("/proc/meminfo")
    if not path.is_file():
        return {}
    out: dict[str, int] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if ":" not in line:
                continue
            key, raw = line.split(":", 1)
            nums = re.findall(r"\d+", raw)
            if not nums:
                continue
            # Values are kB on Linux.
            out[key.strip()] = int(nums[0]) * 1024
    except OSError:
        return {}
    return out


def _cgroup_memory() -> tuple[int | None, int | None]:
    """Return (limit_bytes, usage_bytes) from cgroup v2 or v1 when present."""
    # cgroup v2
    for base in (Path("/sys/fs/cgroup"), Path("/sys/fs/cgroup/memory")):
        limit_p = base / "memory.max"
        usage_p = base / "memory.current"
        if limit_p.is_file() and usage_p.is_file():
            try:
                lim_raw = limit_p.read_text().strip()
                usage = int(usage_p.read_text().strip())
                limit = None if lim_raw == "max" else int(lim_raw)
                return limit, usage
            except (OSError, ValueError):
                pass
        # cgroup v1
        limit_p = base / "memory.limit_in_bytes"
        usage_p = base / "memory.usage_in_bytes"
        if limit_p.is_file() and usage_p.is_file():
            try:
                limit = int(limit_p.read_text().strip())
                usage = int(usage_p.read_text().strip())
                # Huge sentinel means "no limit".
                if limit > (1 << 60):
                    limit = None
                return limit, usage
            except (OSError, ValueError):
                pass
    return None, None


def _process_status_map() -> dict[str, int]:
    status = Path("/proc/self/status")
    if not status.is_file():
        return {}
    out: dict[str, int] = {}
    try:
        for line in status.read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            key, raw = line.split(":", 1)
            nums = re.findall(r"\d+", raw)
            if not nums:
                continue
            # Most Vm* fields are kB; Threads/Pid/FDSize are counts.
            if key.startswith("Vm"):
                out[key] = int(nums[0]) * 1024
            else:
                out[key] = int(nums[0])
    except OSError:
        return {}
    return out


def _process_rss_bytes() -> int | None:
    status = _process_status_map()
    if "VmRSS" in status:
        return status["VmRSS"]
    try:
        import resource
        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux is kB; macOS is bytes.
        if sys_platform_is_linux():
            return int(usage) * 1024
        return int(usage)
    except Exception:
        return None


def _count_open_fds() -> int | None:
    fd_dir = Path("/proc/self/fd")
    if fd_dir.is_dir():
        try:
            return sum(1 for _ in fd_dir.iterdir())
        except OSError:
            pass
    return None


def _read_psi_memory() -> tuple[float | None, float | None]:
    path = Path("/proc/pressure/memory")
    if not path.is_file():
        return None, None
    some = full = None
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            # some avg10=0.00 avg60=0.00 avg300=0.00 total=0
            parts = line.split()
            if not parts:
                continue
            kind = parts[0]
            avgs = {}
            for token in parts[1:]:
                if "=" in token:
                    k, v = token.split("=", 1)
                    try:
                        avgs[k] = float(v)
                    except ValueError:
                        pass
            if kind == "some":
                some = avgs.get("avg10")
            elif kind == "full":
                full = avgs.get("avg10")
    except OSError:
        return None, None
    return some, full


def _drop_caches_writable() -> bool:
    path = Path("/proc/sys/vm/drop_caches")
    if not path.is_file():
        return False
    return os.access(path, os.W_OK)


def list_top_processes(limit: int = 8) -> list[ProcessSnapshot]:
    """Best-effort top RSS processes from /proc (Linux).

    Uses a fixed-size heap so we never materialize every process in memory.
    """
    proc = Path("/proc")
    if not proc.is_dir() or not sys_platform_is_linux():
        return []
    self_pid = os.getpid()
    heap: list[tuple[int, int, ProcessSnapshot]] = []
    tie = 0
    try:
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            status = entry / "status"
            try:
                rss = None
                name = entry.name
                # /proc/<pid>/status lists Name before VmRSS — stop after both.
                for line in status.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines():
                    if line.startswith("Name:"):
                        name = line.split(":", 1)[1].strip() or name
                    elif line.startswith("VmRSS:"):
                        nums = re.findall(r"\d+", line)
                        if nums:
                            rss = int(nums[0]) * 1024
                        break
                if rss is None or rss <= 0:
                    continue
                cmd = name
                try:
                    raw = (entry / "cmdline").read_bytes().replace(
                        b"\x00", b" "
                    ).decode("utf-8", errors="replace").strip()
                    if raw:
                        cmd = raw[:80]
                except OSError:
                    pass
                snap = ProcessSnapshot(
                    pid=pid,
                    name=name,
                    rss_bytes=rss,
                    cmd=cmd,
                    is_self=pid == self_pid,
                )
                item = (rss, tie, snap)
                tie += 1
                if len(heap) < limit:
                    heapq.heappush(heap, item)
                elif rss > heap[0][0]:
                    heapq.heapreplace(heap, item)
            except OSError:
                continue
    except OSError:
        return []
    return [
        snap for _rss, _tie, snap in sorted(heap, key=lambda x: x[0], reverse=True)
    ]


DIAGNOSTICS_TTL_SECONDS = 15.0
_diagnostics_cache: tuple[float, str, HostDiagnostics] | None = None


def collect_diagnostics_cached(
    app_root: Path | None = None,
    data_dir: Path | None = None,
    *,
    ttl: float = DIAGNOSTICS_TTL_SECONDS,
) -> HostDiagnostics:
    """Return host diagnostics, reusing a short-lived cache.

    Same fields as collect_diagnostics(); freshness may lag by ``ttl`` seconds
    on rapid Root portal navigations. Safe for e2-micro RAM.
    """
    global _diagnostics_cache
    root = app_root or updater.get_app_root()
    data = data_dir or (root / "data")
    cache_key = f"{root.resolve()}|{Path(data).resolve()}"
    now = time.monotonic()
    if (
        _diagnostics_cache is not None
        and _diagnostics_cache[1] == cache_key
        and now - _diagnostics_cache[0] < ttl
    ):
        return _diagnostics_cache[2]
    diag = collect_diagnostics(root, data)
    _diagnostics_cache = (now, cache_key, diag)
    return diag


def clear_diagnostics_cache() -> None:
    global _diagnostics_cache
    _diagnostics_cache = None


def reclaim_page_cache(level: int = 3) -> tuple[bool, str]:
    """Ask the kernel to drop caches. Requires write access to drop_caches."""
    if level not in {1, 2, 3}:
        return False, "Invalid drop level (use 1, 2, or 3)."
    path = Path("/proc/sys/vm/drop_caches")
    if not path.is_file():
        return False, "drop_caches is not available on this host."
    if not os.access(path, os.W_OK):
        return False, (
            "This service user cannot write /proc/sys/vm/drop_caches. "
            "Run as root once, or grant the capability, if you need it."
        )
    try:
        # Sync first so dirty pages are flushed before reclaim.
        os.sync()
        path.write_text(f"{level}\n", encoding="utf-8")
    except OSError as exc:
        return False, f"Could not drop caches: {exc}"
    labels = {
        1: "page cache",
        2: "dentries/inodes",
        3: "page cache + dentries/inodes",
    }
    return True, f"Dropped {labels[level]}."


def force_python_gc() -> tuple[int, str]:
    import gc
    before = _process_rss_bytes()
    collected = gc.collect()
    after = _process_rss_bytes()
    if before is not None and after is not None:
        delta = before - after
        return collected, (
            f"Collected {collected} objects; RSS "
            f"{format_bytes(before)} → {format_bytes(after)} "
            f"({format_bytes(delta)} change)."
        )
    return collected, f"Collected {collected} objects."


def sys_platform_is_linux() -> bool:
    return os.name == "posix" and Path("/proc/meminfo").is_file()


def collect_memory() -> MemoryInfo:
    info = MemoryInfo()
    mem = _read_proc_meminfo()
    if mem:
        info.source = "proc"
        info.total_bytes = mem.get("MemTotal")
        info.available_bytes = mem.get("MemAvailable") or mem.get("MemFree")
        info.free_bytes = mem.get("MemFree")
        info.buffers_bytes = mem.get("Buffers")
        info.cached_bytes = mem.get("Cached")
        info.sreclaimable_bytes = mem.get("SReclaimable")
        info.active_bytes = mem.get("Active")
        info.inactive_bytes = mem.get("Inactive")
        info.dirty_bytes = mem.get("Dirty")
        info.writeback_bytes = mem.get("Writeback")
        info.mapped_bytes = mem.get("Mapped")
        info.shmem_bytes = mem.get("Shmem")
        info.commit_limit_bytes = mem.get("CommitLimit")
        info.committed_as_bytes = mem.get("Committed_AS")
        info.swap_cached_bytes = mem.get("SwapCached")
        if info.total_bytes is not None and info.available_bytes is not None:
            info.used_bytes = max(0, info.total_bytes - info.available_bytes)
            if info.total_bytes:
                info.percent_used = round(
                    100.0 * info.used_bytes / info.total_bytes, 1
                )
                info.percent_available = round(
                    100.0 * info.available_bytes / info.total_bytes, 1
                )
        info.swap_total_bytes = mem.get("SwapTotal")
        info.swap_free_bytes = mem.get("SwapFree")
        if info.swap_total_bytes is not None and info.swap_free_bytes is not None:
            info.swap_used_bytes = max(
                0, info.swap_total_bytes - info.swap_free_bytes
            )
    else:
        # Fallback for macOS / local dev — process-only view.
        info.source = "fallback"
        try:
            page = os.sysconf("SC_PAGE_SIZE")
            phys = os.sysconf("SC_PHYS_PAGES")
            avail = os.sysconf("SC_AVPHYS_PAGES")
            info.total_bytes = page * phys
            info.available_bytes = page * avail
            info.used_bytes = info.total_bytes - info.available_bytes
            if info.total_bytes:
                info.percent_used = round(
                    100.0 * info.used_bytes / info.total_bytes, 1
                )
                info.percent_available = round(
                    100.0 * info.available_bytes / info.total_bytes, 1
                )
        except (ValueError, OSError, AttributeError):
            pass

    status = _process_status_map()
    info.process_rss_bytes = status.get("VmRSS") or _process_rss_bytes()
    info.process_rss_peak_bytes = status.get("VmHWM")
    info.process_vms_bytes = status.get("VmSize")
    info.process_threads = status.get("Threads")
    info.process_pid = os.getpid()
    info.process_fds = _count_open_fds()

    cgroup_limit, cgroup_usage = _cgroup_memory()
    info.cgroup_limit_bytes = cgroup_limit
    info.cgroup_usage_bytes = cgroup_usage
    if cgroup_limit and cgroup_usage is not None:
        info.cgroup_percent = round(100.0 * cgroup_usage / cgroup_limit, 1)

    some, full = _read_psi_memory()
    info.pressure_some_avg10 = some
    info.pressure_full_avg10 = full
    info.drop_caches_writable = _drop_caches_writable()
    info.top_processes = list_top_processes(8)
    return info


def collect_disks(app_root: Path, data_dir: Path) -> list[DiskInfo]:
    disks: list[DiskInfo] = []
    seen: set[str] = set()

    def add(path: Path, label: str) -> None:
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            disks.append(DiskInfo(path=str(path), label=label))
            return
        # Dedupe by device totals so / and /opt on same FS show once + path note.
        key = f"{usage.total}:{usage.free}"
        if key in seen and label != "App install":
            return
        seen.add(key)
        percent = (
            round(100.0 * usage.used / usage.total, 1) if usage.total else None
        )
        disks.append(DiskInfo(
            path=str(path),
            total_bytes=usage.total,
            used_bytes=usage.used,
            free_bytes=usage.free,
            percent_used=percent,
            label=label,
        ))

    add(Path("/"), "Root filesystem")
    add(app_root, "App install")
    add(data_dir, "Data directory")
    return disks


def collect_diagnostics(app_root: Path | None = None,
                        data_dir: Path | None = None) -> HostDiagnostics:
    root = app_root or updater.get_app_root()
    data = data_dir or (root / "data")
    diag = HostDiagnostics(
        memory=collect_memory(),
        disks=collect_disks(root, data),
        cpu_count=os.cpu_count(),
        platform=f"{os.uname().sysname} {os.uname().release}" if hasattr(os, "uname") else os.name,
    )
    try:
        diag.hostname = os.uname().nodename if hasattr(os, "uname") else None
    except OSError:
        diag.hostname = None

    try:
        load = os.getloadavg()
        diag.load_1, diag.load_5, diag.load_15 = load
    except (OSError, AttributeError):
        pass

    uptime_path = Path("/proc/uptime")
    if uptime_path.is_file():
        try:
            diag.host_uptime_seconds = float(
                uptime_path.read_text().split()[0]
            )
        except (OSError, ValueError, IndexError):
            pass
    else:
        # Best-effort: process start isn't host uptime; leave None on macOS.
        pass

    # e2-micro oriented hints (1 vCPU, ~1 GB RAM, free disk often 10–30 GB).
    mem = diag.memory
    if mem.total_bytes is not None:
        gb = mem.total_bytes / (1024 ** 3)
        if gb <= 1.25:
            diag.e2_micro_hints.append(
                f"Host RAM looks like an e2-micro class machine (~{gb:.2f} GiB)."
            )
    if mem.cgroup_limit_bytes is not None:
        diag.e2_micro_hints.append(
            f"systemd/cgroup memory cap: {format_bytes(mem.cgroup_limit_bytes)} "
            "(service MemoryMax)."
        )
    if diag.cpu_count == 1:
        diag.e2_micro_hints.append("Single vCPU — keep poll interval gentle.")
    for disk in diag.disks:
        if disk.free_bytes is not None and disk.free_bytes < 512 * 1024 * 1024:
            diag.e2_micro_hints.append(
                f"Low free disk on {disk.label}: {format_bytes(disk.free_bytes)}."
            )
        if (
            disk.percent_used is not None
            and disk.percent_used >= 85
            and disk.label == "Root filesystem"
        ):
            diag.e2_micro_hints.append(
                f"Root disk is {disk.percent_used}% full — prune logs or enlarge disk."
            )
    return diag


def is_secret_name(name: str) -> bool:
    lower = name.lower()
    if name in SECRET_NAMES or lower in SECRET_NAMES:
        return True
    return any(lower.endswith(suf) for suf in SECRET_SUFFIXES)


def _safe_rel(rel: str) -> str:
    raw = (rel or "").replace("\\", "/").strip().lstrip("/")
    parts = [p for p in raw.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError("Path escapes the install directory.")
    if any(p in BLOCKED_DIR_NAMES for p in parts):
        raise ValueError("That directory is not browsable.")
    return "/".join(parts)


def resolve_under_root(rel: str, app_root: Path | None = None) -> tuple[Path, str]:
    """Resolve a relative path under the app root. Raises ValueError if unsafe."""
    root = (app_root or updater.get_app_root()).resolve()
    cleaned = _safe_rel(rel)
    target = (root / cleaned).resolve() if cleaned else root
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError("Path escapes the install directory.") from exc
    return target, cleaned


def list_directory(rel: str = "", app_root: Path | None = None) -> BrowserListing:
    root = (app_root or updater.get_app_root()).resolve()
    try:
        target, cleaned = resolve_under_root(rel, root)
    except ValueError as exc:
        return BrowserListing(
            root=str(root),
            rel_path="",
            abs_path=str(root),
            parent_rel=None,
            crumbs=[("install", "")],
            entries=[],
            error=str(exc),
            can_upload=False,
        )

    if not target.exists():
        return BrowserListing(
            root=str(root),
            rel_path=cleaned,
            abs_path=str(target),
            parent_rel=None,
            crumbs=[("install", "")],
            entries=[],
            error="Path not found.",
            can_upload=False,
        )
    if not target.is_dir():
        return BrowserListing(
            root=str(root),
            rel_path=cleaned,
            abs_path=str(target),
            parent_rel=str(Path(cleaned).parent).replace("\\", "/")
            if cleaned else None,
            crumbs=[("install", "")],
            entries=[],
            error="Not a directory.",
            can_upload=False,
        )

    crumbs: list[tuple[str, str]] = [("install", "")]
    if cleaned:
        acc: list[str] = []
        for part in cleaned.split("/"):
            acc.append(part)
            crumbs.append((part, "/".join(acc)))

    parent_rel = None
    if cleaned:
        parent = str(Path(cleaned).parent).replace("\\", "/")
        parent_rel = "" if parent == "." else parent

    entries: list[FileEntry] = []
    try:
        children = sorted(
            target.iterdir(),
            key=lambda p: (not p.is_dir(), p.name.lower()),
        )
    except OSError as exc:
        return BrowserListing(
            root=str(root),
            rel_path=cleaned,
            abs_path=str(target),
            parent_rel=parent_rel,
            crumbs=crumbs,
            entries=[],
            error=f"Cannot list directory: {exc}",
            can_upload=False,
        )

    for child in children[:MAX_LIST_ENTRIES]:
        name = child.name
        if name in BLOCKED_DIR_NAMES:
            continue
        # Hide dotfiles except we already block .git; still skip other dots
        # that look like env/secrets tooling.
        if name.startswith(".") and name not in {".gitignore", ".venv"}:
            if is_secret_name(name) or name in {".DS_Store"}:
                if is_secret_name(name):
                    # Show as protected placeholder, no size/content.
                    rel_path = f"{cleaned}/{name}" if cleaned else name
                    entries.append(FileEntry(
                        name=name,
                        rel_path=rel_path,
                        is_dir=False,
                        size_bytes=None,
                        modified_at=None,
                        protected=True,
                        writable=False,
                    ))
                continue
        rel_path = f"{cleaned}/{name}" if cleaned else name
        protected = is_secret_name(name)
        try:
            st = child.stat()
            size = None if child.is_dir() or protected else st.st_size
            modified = datetime.fromtimestamp(
                st.st_mtime, tz=timezone.utc
            ).strftime("%Y-%m-%d %H:%M")
        except OSError:
            size = None
            modified = None
        writable = (
            not protected
            and child.is_file()
            and os.access(child, os.W_OK)
        )
        entries.append(FileEntry(
            name=name,
            rel_path=rel_path,
            is_dir=child.is_dir(),
            size_bytes=size,
            modified_at=modified,
            protected=protected,
            writable=writable,
        ))

    # Uploads/deletes only under data/ (not the install root or code tree).
    can_upload = cleaned == "data" or cleaned.startswith("data/")

    return BrowserListing(
        root=str(root),
        rel_path=cleaned,
        abs_path=str(target),
        parent_rel=parent_rel,
        crumbs=crumbs,
        entries=entries,
        can_upload=can_upload,
    )


def save_browser_upload(
    rel_dir: str,
    filename: str,
    stream,
    *,
    app_root: Path | None = None,
    max_bytes: int = MAX_BROWSER_UPLOAD_BYTES,
) -> str:
    """Save an uploaded file into a browsable data/ path. Returns relative path."""
    target_dir, cleaned = resolve_under_root(rel_dir, app_root)
    if not (cleaned == "data" or cleaned.startswith("data/")):
        raise ValueError(
            "Browser uploads are limited to the data/ directory. "
            "Use Update package for code releases."
        )
    if not target_dir.is_dir():
        raise ValueError("Destination is not a directory.")

    safe_name = Path(filename).name
    if not safe_name or safe_name in {".", ".."}:
        raise ValueError("Invalid filename.")
    if is_secret_name(safe_name):
        raise ValueError("That filename is reserved for secrets.")
    if "/" in safe_name or "\\" in safe_name:
        raise ValueError("Invalid filename.")

    dest = target_dir / safe_name
    # Ensure still under root / data.
    resolve_under_root(
        f"{cleaned}/{safe_name}" if cleaned else safe_name,
        app_root,
    )

    written = 0
    tmp = dest.with_suffix(dest.suffix + ".partial")
    try:
        with tmp.open("wb") as out:
            while True:
                chunk = stream.read(1024 * 64)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise ValueError(
                        f"File too large (max {format_bytes(max_bytes)})."
                    )
                out.write(chunk)
        tmp.replace(dest)
        dest.chmod(0o644)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise

    return f"{cleaned}/{safe_name}" if cleaned else safe_name


def delete_browser_file(
    rel: str, *, app_root: Path | None = None,
) -> str:
    target, cleaned = resolve_under_root(rel, app_root)
    if not cleaned.startswith("data/"):
        raise ValueError("Only files under data/ can be deleted from the browser.")
    if is_secret_name(target.name):
        raise ValueError("Protected secret files cannot be deleted here.")
    if target.is_dir():
        raise ValueError("Directory delete is not supported from the browser.")
    if not target.is_file():
        raise ValueError("File not found.")
    target.unlink()
    return cleaned


def mkdir_browser(
    rel_dir: str, name: str, *, app_root: Path | None = None,
) -> str:
    parent, cleaned = resolve_under_root(rel_dir, app_root)
    if not (cleaned == "data" or cleaned.startswith("data/")):
        raise ValueError("New folders are limited to data/.")
    safe = Path(name).name.strip()
    if not safe or not re.match(r"^[A-Za-z0-9._-]{1,64}$", safe):
        raise ValueError(
            "Folder names: 1–64 chars, letters/numbers/._- only."
        )
    if is_secret_name(safe) or safe in BLOCKED_DIR_NAMES:
        raise ValueError("That folder name is not allowed.")
    dest = parent / safe
    dest.mkdir(parents=False, exist_ok=False)
    return f"{cleaned}/{safe}" if cleaned else safe

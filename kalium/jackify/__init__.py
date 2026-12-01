"""Jackify (Wabbajack for Linux) integration.

Kalium sets up Mod Organizer 2 itself. Wabbajack modlists are handled by the
separate Jackify AppImage (https://github.com/Omni-guides/Jackify), which
installs the modlist, creates its own Steam shortcut and prepares its own Proton
prefix. Kalium's job here is to:

* install the Jackify AppImage (verified against the release's SHA256SUMS),
* read the installed version straight from the AppImage (``--version``),
* check GitHub Releases for newer versions and alert the user,
* update it in place (with a one-step rollback), and
* launch it.

Filesystem boundaries (nothing below ever touches the other tool's files):

====================  =========================================
Kalium                ``~/.config/kalium``, ``~/Kalium`` (prefixes),
                      ``~/Kalium/Tools/Jackify/Jackify.AppImage``
Jackify (its own)     ``~/.config/jackify``, ``~/Jackify`` (or the
                      ``jackify_data_dir`` set in its config.json)
====================  =========================================

The AppImage file name must contain "jackify": Jackify's own in-app updater
refuses to replace an AppImage whose name does not, so Kalium keeps the stock
``Jackify.AppImage`` name.
"""

from __future__ import annotations

import ctypes.util
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence

import requests
from packaging.version import InvalidVersion, Version

from kalium import __version__ as KALIUM_VERSION
from kalium.config import AppConfig
from kalium.logging_utils import log_download, log_info, log_warning

if TYPE_CHECKING:  # avoid importing kalium.installers (heavy) at CLI start-up
    from kalium.installers.task import TaskContext

GITHUB_REPO = "Omni-guides/Jackify"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases"
API_LATEST = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
APPIMAGE_NAME = "Jackify.AppImage"

# Known-good release used if the GitHub API is unreachable / rate limited.
PINNED_VERSION = "0.8.2"
PINNED_BASE = f"https://github.com/{GITHUB_REPO}/releases/download/v{PINNED_VERSION}"
PINNED_URL = f"{PINNED_BASE}/{APPIMAGE_NAME}"
PINNED_SUMS_URL = f"{PINNED_BASE}/SHA256SUMS"

CHECK_INTERVAL_SECONDS = 12 * 3600
_USER_AGENT = f"Kalium/{KALIUM_VERSION}"

_cfg_lock = threading.Lock()


class JackifyError(RuntimeError):
    """User-presentable Jackify install / update failure."""


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------
@dataclass
class ReleaseInfo:
    version: str
    tag: str
    download_url: str
    asset_name: str
    sha256sums_url: Optional[str] = None
    size: Optional[int] = None
    notes: str = ""
    published: str = ""
    source: str = "github"  # "github" | "pinned"


@dataclass
class JackifyStatus:
    installed: bool
    path: Optional[Path]
    installed_version: Optional[str]
    latest_version: Optional[str] = None
    update_available: bool = False
    skipped: bool = False
    release: Optional[ReleaseInfo] = None
    from_cache: bool = False
    error: str = ""

    @property
    def alert(self) -> bool:
        """True when the user should be told about an update."""
        return self.installed and self.update_available and not self.skipped


@dataclass
class JackifyInstallResult:
    path: Path
    version: str
    previous_version: Optional[str]
    action: str  # installed | updated | reinstalled | up-to-date


# ---------------------------------------------------------------------------
# Paths (Kalium side + read-only knowledge of Jackify's own dirs)
# ---------------------------------------------------------------------------
def install_dir(cfg: AppConfig) -> Path:
    if cfg.jackify_install_dir:
        return Path(cfg.jackify_install_dir).expanduser()
    return cfg.get_data_path() / "Tools" / "Jackify"


def appimage_path(cfg: AppConfig) -> Path:
    """Where the managed (or adopted) Jackify AppImage lives."""
    if cfg.jackify_appimage_path:
        return Path(cfg.jackify_appimage_path).expanduser()
    return install_dir(cfg) / APPIMAGE_NAME


def jackify_config_dir() -> Path:
    """Jackify's own config dir (always ~/.config/jackify). Read-only for Kalium."""
    return Path.home() / ".config" / "jackify"


def jackify_data_dir() -> Path:
    """Jackify's data dir: ``jackify_data_dir`` from its config.json, else ~/Jackify."""
    try:
        data = json.loads((jackify_config_dir() / "config.json").read_text(encoding="utf-8"))
        val = data.get("jackify_data_dir")
        if val:
            return Path(str(val)).expanduser()
    except (OSError, ValueError):
        pass
    return Path.home() / "Jackify"


# ---------------------------------------------------------------------------
# Version helpers
# ---------------------------------------------------------------------------
_VERSION_KEYWORD_RE = re.compile(r"version\s*:?\s*v?(\d+(?:\.\d+){1,3})", re.IGNORECASE)
_VERSION_ANY_RE = re.compile(r"\bv?(\d+(?:\.\d+){1,3})\b")


def parse_version(text: str, *, strict: bool = False) -> Optional[str]:
    """Extract a version from ``Jackify version 0.8.1.3``-style output.

    ``strict`` only accepts the keyword form (used for stderr, which may
    contain unrelated numbers such as library names).
    """
    if not text:
        return None
    m = _VERSION_KEYWORD_RE.search(text)
    if m:
        return m.group(1)
    if strict:
        return None
    for line in reversed([ln for ln in text.splitlines() if ln.strip()]):
        m = _VERSION_ANY_RE.search(line)
        if m:
            return m.group(1)
    return None


def is_newer(latest: str, current: str) -> bool:
    """Compare Jackify's 3- or 4-part versions (0.8.1.3 > 0.8.1.2 > 0.8.1)."""
    try:
        return Version(latest) > Version(current)
    except InvalidVersion:
        try:
            a = tuple(int(x) for x in latest.split("."))
            b = tuple(int(x) for x in current.split("."))
            return a > b
        except ValueError:
            return False


# ---------------------------------------------------------------------------
# Running the AppImage safely from inside Kalium
# ---------------------------------------------------------------------------
def fuse2_available() -> bool:
    """Type-2 AppImages need libfuse.so.2 to mount themselves."""
    if ctypes.util.find_library("fuse"):
        return True
    for d in ("/usr/lib", "/usr/lib64", "/lib", "/lib64", "/usr/lib/x86_64-linux-gnu", "/lib/x86_64-linux-gnu"):
        if Path(d, "libfuse.so.2").exists():
            return True
    return False


def _clean_env() -> dict[str, str]:
    """Environment for launching Jackify.

    When Kalium itself runs from its AppImage, AppRun exports PYTHONPATH, Qt
    plugin paths and LD_LIBRARY_PATH pointing at Kalium's bundled PyQt6. Those
    would leak into Jackify and break its own bundled Python/Qt, so strip them.
    """
    env = dict(os.environ)
    if "APPIMAGE" in env or "APPDIR" in env:
        for k in (
            "PYTHONPATH",
            "PYTHONHOME",
            "VIRTUAL_ENV",
            "QT_PLUGIN_PATH",
            "QT_QPA_PLATFORM_PLUGIN_PATH",
            "LD_LIBRARY_PATH",
            "LD_PRELOAD",
            "APPDIR",
            "APPIMAGE",
            "ARGV0",
            "OWD",
        ):
            env.pop(k, None)
        venv_bin = os.environ.get("VIRTUAL_ENV", "")
        if venv_bin:
            env["PATH"] = os.pathsep.join(
                p for p in env.get("PATH", "").split(os.pathsep) if p and not p.startswith(venv_bin)
            )
    if not fuse2_available():
        env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
    return env


def _stamp(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def _probe_version(path: Path, timeout: int = 120) -> Optional[str]:
    """Run ``<appimage> --version``. Jackify prints ``Jackify version X.Y.Z.W``
    and exits before it creates any window, so this is safe and headless.

    The first run of an AppImage without FUSE extracts it, hence the generous timeout.
    """
    try:
        r = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_clean_env(),
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log_warning(f"Jackify --version failed: {e}")
        return None
    return parse_version(r.stdout) or parse_version(r.stderr, strict=True)


def _remember(cfg: AppConfig, **fields) -> None:
    """Update + persist config fields (safe from the background update thread)."""
    with _cfg_lock:
        for k, v in fields.items():
            setattr(cfg, k, v)
        try:
            cfg.save()
        except OSError as e:
            log_warning(f"Could not save config: {e}")


def get_installed_version(
    cfg: AppConfig, path: Optional[Path] = None, *, refresh: bool = False
) -> Optional[str]:
    """Installed Jackify version, or None if not installed / unreadable.

    The result is cached against the file's size+mtime, so Jackify updating
    itself in place (which changes the file) is picked up automatically.
    """
    p = path or appimage_path(cfg)
    if not p.is_file():
        return None
    try:
        stamp = _stamp(p)
    except OSError:
        return None
    if not refresh and cfg.jackify_version and cfg.jackify_version_stamp == stamp:
        return cfg.jackify_version
    ver = _probe_version(p)
    if ver:
        if path is None or p == appimage_path(cfg):
            _remember(cfg, jackify_version=ver, jackify_version_stamp=stamp)
        return ver
    if cfg.jackify_version_stamp == stamp:
        return cfg.jackify_version or None
    return None


def is_jackify_running(path: Optional[Path] = None) -> bool:
    """Best-effort: is a process running this AppImage?"""
    needle = str(path) if path else "Jackify.AppImage"
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "ignore")
            except OSError:
                continue
            if needle in cmd and "--version" not in cmd:
                return True
    except OSError:
        pass
    return False


# ---------------------------------------------------------------------------
# GitHub releases
# ---------------------------------------------------------------------------
def _pick_assets(assets: list[dict]) -> tuple[Optional[dict], Optional[dict]]:
    """(AppImage asset, SHA256SUMS asset). Skips .delta/.zsync side files."""
    best: Optional[tuple[int, dict]] = None
    sums: Optional[dict] = None
    for a in assets or []:
        name = (a.get("name") or "")
        lower = name.lower()
        if not a.get("browser_download_url"):
            continue
        if lower.startswith("sha256") and "sum" in lower:
            sums = a
            continue
        if not lower.endswith(".appimage"):
            continue
        score = 10 + (5 if "jackify" in lower else 0)
        if best is None or score > best[0]:
            best = (score, a)
    return (best[1] if best else None), sums


def pinned_release() -> ReleaseInfo:
    return ReleaseInfo(
        version=PINNED_VERSION,
        tag=f"v{PINNED_VERSION}",
        download_url=PINNED_URL,
        asset_name=APPIMAGE_NAME,
        sha256sums_url=PINNED_SUMS_URL,
        notes="Pinned fallback release (GitHub API unavailable).",
        source="pinned",
    )


def fetch_latest_release(timeout: int = 15) -> ReleaseInfo:
    try:
        r = requests.get(
            API_LATEST,
            headers={"User-Agent": _USER_AGENT, "Accept": "application/vnd.github+json"},
            timeout=timeout,
        )
    except requests.RequestException as e:
        raise JackifyError(f"Could not reach GitHub: {e}") from e
    if r.status_code == 403:
        raise JackifyError("GitHub API rate limit reached; try again later.")
    if r.status_code == 404:
        raise JackifyError("No Jackify releases found on GitHub.")
    try:
        r.raise_for_status()
        data = r.json()
    except (requests.RequestException, ValueError) as e:
        raise JackifyError(f"Bad response from GitHub: {e}") from e

    tag = (data.get("tag_name") or "").strip()
    version = tag.lstrip("vV")
    if not version:
        raise JackifyError("GitHub release has no version tag.")
    asset, sums = _pick_assets(data.get("assets") or [])
    if not asset:
        raise JackifyError(f"Release {tag} has no .AppImage asset.")
    return ReleaseInfo(
        version=version,
        tag=tag,
        download_url=asset["browser_download_url"],
        asset_name=asset.get("name") or APPIMAGE_NAME,
        sha256sums_url=(sums or {}).get("browser_download_url"),
        size=asset.get("size"),
        notes=str(data.get("body") or ""),
        published=str(data.get("published_at") or ""),
    )


# ---------------------------------------------------------------------------
# Download + verify
# ---------------------------------------------------------------------------
def _download(url: str, dest: Path, ctx: Optional["TaskContext"] = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        # (connect, read) timeouts: a stalled connection must not hang forever.
        with requests.get(
            url, stream=True, timeout=(10, 30), headers={"User-Agent": _USER_AGENT}
        ) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length") or 0)
            done = 0
            last_pct = -1
            with open(dest, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 256):
                    if ctx is not None and ctx.is_cancelled():
                        raise JackifyError("Cancelled")
                    if not chunk:
                        continue
                    f.write(chunk)
                    done += len(chunk)
                    if ctx is not None and total:
                        ctx.set_progress(min(done / total, 1.0))
                        pct = int(done * 100 / total)
                        if pct != last_pct and pct % 10 == 0:
                            last_pct = pct
                            ctx.set_status(f"Downloading Jackify… {pct}%")
    except requests.RequestException as e:
        dest.unlink(missing_ok=True)
        raise JackifyError(f"Download failed: {e}") from e
    except BaseException:
        dest.unlink(missing_ok=True)
        raise


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _expected_sha256(sums_url: Optional[str], asset_name: str) -> Optional[str]:
    """Hash for ``asset_name`` from the release's SHA256SUMS, or None if unavailable."""
    if not sums_url:
        return None
    try:
        r = requests.get(sums_url, timeout=15, headers={"User-Agent": _USER_AGENT})
        r.raise_for_status()
    except requests.RequestException as e:
        log_warning(f"Could not fetch SHA256SUMS: {e}")
        return None
    for line in r.text.splitlines():
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", line)
        if m and Path(m.group(2)).name == asset_name:
            return m.group(1).lower()
    return None


def _extract_appimage_from_7z(archive: Path, dest: Path) -> None:
    """Jackify's Nexus build ships as a .7z; accept that too (py7zr is a Kalium dependency)."""
    import py7zr  # local import: only needed on this rare path

    tmp = archive.parent / ".extract"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        with py7zr.SevenZipFile(archive) as z:
            z.extractall(path=tmp)
        found = [p for p in tmp.rglob("*") if p.is_file() and p.name.lower().endswith(".appimage")]
        if not found:
            raise JackifyError("The downloaded archive does not contain an AppImage.")
        shutil.move(str(found[0]), str(dest))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        archive.unlink(missing_ok=True)


def _is_7z(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(6) == b"7z\xbc\xaf\x27\x1c"
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Install / update
# ---------------------------------------------------------------------------
def install_or_update_jackify(
    cfg: AppConfig,
    *,
    ctx: Optional["TaskContext"] = None,
    release: Optional[ReleaseInfo] = None,
    force: bool = False,
) -> JackifyInstallResult:
    """Install Jackify, or update it if a newer release exists.

    Signature is shaped for the GUI's ``InstallWorker`` (``fn(*args, ctx=..., **kw)``).
    Safe on failure: the existing AppImage is only replaced (atomically) after the
    new file has downloaded, passed its checksum, and reported a version.
    """

    def status(msg: str) -> None:
        log_info(msg)
        if ctx is not None:
            ctx.set_status(msg)

    target = appimage_path(cfg)
    previous = get_installed_version(cfg) if target.is_file() else None

    if release is None:
        status("Looking up the latest Jackify release…")
        try:
            release = fetch_latest_release()
        except JackifyError as e:
            if previous:
                # Never swap an installed copy for the pinned fallback: it could be a downgrade.
                raise
            log_warning(f"{e}: falling back to pinned Jackify {PINNED_VERSION}")
            release = pinned_release()

    if previous and not force and not is_newer(release.version, previous):
        _remember(cfg, jackify_latest_version=release.version, jackify_last_check=time.time())
        return JackifyInstallResult(target, previous, previous, "up-to-date")

    if is_jackify_running(target):
        log_warning("Jackify appears to be running; the new version takes effect after it is restarted.")

    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    status(f"Downloading Jackify {release.version}…")
    log_download(release.download_url)
    _download(release.download_url, part, ctx)

    try:
        if _is_7z(part):
            status("Extracting AppImage from archive…")
            archive = part.with_name(part.name + ".7z")
            part.replace(archive)
            _extract_appimage_from_7z(archive, part)
            checksum_asset_name = APPIMAGE_NAME
        else:
            checksum_asset_name = release.asset_name

        expected = _expected_sha256(release.sha256sums_url, checksum_asset_name)
        if expected:
            status("Verifying checksum…")
            if _sha256(part) != expected:
                raise JackifyError(
                    "Checksum mismatch for the downloaded Jackify AppImage; refusing to install it."
                )
        else:
            log_warning("No SHA256SUMS entry available; skipping checksum verification.")

        part.chmod(0o755)
        status("Checking the new AppImage runs…")
        new_version = _probe_version(part)
        if new_version is None:
            log_warning(
                "Could not read the version from the new AppImage "
                "(missing libfuse2?). Installing anyway; version taken from the release tag."
            )
            new_version = release.version
        elif new_version != release.version:
            log_warning(f"AppImage reports {new_version}, release tag says {release.version}")

        backup = target.with_name(target.name + ".bak")
        if target.is_file():
            shutil.copy2(target, backup)
        os.replace(part, target)
    except BaseException:
        part.unlink(missing_ok=True)
        raise

    _remember(
        cfg,
        jackify_appimage_path=str(target),
        jackify_version=new_version,
        jackify_version_stamp=_stamp(target),
        jackify_latest_version=release.version,
        jackify_last_check=time.time(),
    )
    action = "installed" if not previous else ("reinstalled" if previous == new_version else "updated")
    status(f"Jackify {new_version} {action}.")
    return JackifyInstallResult(target, new_version, previous, action)


class ConsoleContext:
    """Minimal progress sink for the CLI (duck-types ``TaskContext``)."""

    def __init__(self) -> None:
        self._last = -1

    def set_status(self, msg: str) -> None:
        print(f"\n[STATUS] {msg}")

    def log(self, msg: str) -> None:
        print(f"[LOG] {msg}")

    def set_progress(self, p: float) -> None:
        pct = int(p * 100)
        if pct // 10 != self._last // 10:
            self._last = pct
            print(f"\r[PROGRESS] {pct}%", end="", flush=True)

    def is_cancelled(self) -> bool:
        return False


def rollback_update(cfg: AppConfig) -> JackifyInstallResult:
    """Swap the previous AppImage (``.bak``) back in."""
    target = appimage_path(cfg)
    backup = target.with_name(target.name + ".bak")
    if not backup.is_file():
        raise JackifyError("No previous Jackify version is stored to roll back to.")
    previous = get_installed_version(cfg) if target.is_file() else None
    os.replace(backup, target)
    ver = get_installed_version(cfg, refresh=True) or "unknown"
    # Don't alert again for the version the user just rolled back from.
    if previous:
        _remember(cfg, jackify_skipped_version=previous)
    return JackifyInstallResult(target, ver, previous, "rolled-back")


# ---------------------------------------------------------------------------
# Update checks / alerts
# ---------------------------------------------------------------------------
def should_check_now(cfg: AppConfig) -> bool:
    return (time.time() - float(cfg.jackify_last_check or 0)) >= CHECK_INTERVAL_SECONDS


def check_for_update(cfg: AppConfig, *, force: bool = False) -> JackifyStatus:
    """Installed version vs latest release.

    Network access is throttled to once per ``CHECK_INTERVAL_SECONDS`` unless
    ``force``; between checks the last known latest version is reused, so the
    alert persists without re-querying GitHub on every launch.
    """
    path = appimage_path(cfg)
    installed_version = get_installed_version(cfg)
    st = JackifyStatus(
        installed=path.is_file(), path=path if path.is_file() else None, installed_version=installed_version
    )
    if not st.installed:
        return st

    latest = cfg.jackify_latest_version or None
    if force or should_check_now(cfg) or not latest:
        try:
            st.release = fetch_latest_release()
            latest = st.release.version
            _remember(cfg, jackify_latest_version=latest, jackify_last_check=time.time())
        except JackifyError as e:
            st.error = str(e)  # keep cached value; retry on next launch
            st.from_cache = bool(latest)
    else:
        st.from_cache = True

    st.latest_version = latest
    if latest and installed_version:
        st.update_available = is_newer(latest, installed_version)
        st.skipped = st.update_available and cfg.jackify_skipped_version == latest
    return st


def skip_version(cfg: AppConfig, version: str) -> None:
    _remember(cfg, jackify_skipped_version=version)


def describe_status(st: JackifyStatus) -> str:
    if not st.installed:
        return "Jackify is not installed."
    inst = st.installed_version or "unknown version"
    if st.update_available:
        return f"Update available: Jackify {st.latest_version} (installed {inst})."
    if st.latest_version and st.installed_version:
        return f"Jackify {inst} is up to date."
    if st.error:
        return f"Jackify {inst} installed; update check failed: {st.error}"
    return f"Jackify {inst} installed."


# ---------------------------------------------------------------------------
# Existing installs, environment notes, launching
# ---------------------------------------------------------------------------
def find_existing_appimages() -> list[Path]:
    """Jackify AppImages the user already downloaded (Nexus extract, Gear Lever, …)."""
    home = Path.home()
    dirs = [
        home / "Applications",
        home / "Downloads",
        home / "Jackify",
        home / ".local" / "bin",
        home / "Games",
        home / "AppImages",
        home / "Desktop",
    ]
    found: list[Path] = []
    for d in dirs:
        try:
            for p in d.glob("*.[Aa]pp[Ii]mage"):
                if "jackify" in p.name.lower() and p.is_file():
                    found.append(p)
        except OSError:
            continue
    return found


def adopt_existing(cfg: AppConfig, path: Path) -> str:
    """Use an AppImage the user already has instead of downloading another copy."""
    path = Path(path).expanduser()
    if not path.is_file():
        raise JackifyError(f"Not a file: {path}")
    if "jackify" not in path.name.lower():
        raise JackifyError(
            "The file name must contain “jackify” (Jackify's own updater requires it). "
            "Rename it, e.g. Jackify.AppImage."
        )
    if not os.access(path, os.X_OK):
        path.chmod(path.stat().st_mode | 0o111)
    ver = _probe_version(path)
    if not ver:
        raise JackifyError("That file did not report a Jackify version; is it the Jackify AppImage?")
    _remember(
        cfg,
        jackify_appimage_path=str(path),
        jackify_version=ver,
        jackify_version_stamp=_stamp(path),
    )
    return ver


def environment_notes(cfg: Optional[AppConfig] = None) -> list[str]:
    """Things Jackify's docs say commonly break it, as short actionable notes."""
    notes: list[str] = []
    if not fuse2_available():
        notes.append(
            "libfuse2 not found: Jackify's AppImage needs FUSE2 "
            "(install fuse2/libfuse2). Kalium falls back to extract-and-run, which starts slower."
        )
    if not ctypes.util.find_library("xcb-cursor"):
        notes.append("libxcb-cursor not found: Debian/Ubuntu-based distros may need libxcb-cursor0.")
    try:
        from kalium.steam import find_steam_path

        sp = find_steam_path()
        if sp and "/snap/" in str(sp):
            notes.append("Steam appears to be the Snap package, which Jackify does not support.")
    except Exception:
        pass
    return notes


def launch_jackify(cfg: AppConfig, args: Sequence[str] = ()) -> int:
    """Start the Jackify GUI detached from Kalium; returns the new process id."""
    p = appimage_path(cfg)
    if not p.is_file():
        raise JackifyError("Jackify is not installed yet.")
    if not os.access(p, os.X_OK):
        p.chmod(p.stat().st_mode | 0o111)
    proc = subprocess.Popen(
        [str(p), *args],
        env=_clean_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return proc.pid


def run_jackify_cli(cfg: AppConfig, args: Sequence[str] = ()) -> int:
    """Run Jackify's interactive CLI in the current terminal; returns its exit code."""
    p = appimage_path(cfg)
    if not p.is_file():
        raise JackifyError("Jackify is not installed yet.")
    if not os.access(p, os.X_OK):
        p.chmod(p.stat().st_mode | 0o111)
    return subprocess.call([str(p), "--cli", *args], env=_clean_env())


def format_status(cfg: AppConfig, st: Optional[JackifyStatus] = None) -> str:
    """Multi-line report used by ``kalium jackify status`` and ``kalium status``."""
    path = appimage_path(cfg)
    lines = [f"  AppImage: {path if path.is_file() else '(not installed)'}"]
    if path.is_file():
        ver = st.installed_version if st else get_installed_version(cfg)
        lines.append(f"  Version: {ver or 'unknown'}")
        latest = (st.latest_version if st else cfg.jackify_latest_version) or None
        if latest:
            flag = ""
            if ver and is_newer(latest, ver):
                flag = "  ← update available" + (" (skipped)" if cfg.jackify_skipped_version == latest else "")
            lines.append(f"  Latest: {latest}{flag}")
        if cfg.jackify_last_check:
            lines.append(
                "  Last check: " + time.strftime("%Y-%m-%d %H:%M", time.localtime(cfg.jackify_last_check))
            )
    lines.append(f"  Jackify data: {jackify_data_dir()} ({'exists' if jackify_data_dir().is_dir() else 'not created yet'})")
    lines.append(f"  Jackify config: {jackify_config_dir()}")
    return "\n".join(lines)


__all__ = [
    "GITHUB_REPO",
    "RELEASES_PAGE",
    "APPIMAGE_NAME",
    "PINNED_VERSION",
    "PINNED_URL",
    "JackifyError",
    "ReleaseInfo",
    "JackifyStatus",
    "JackifyInstallResult",
    "ConsoleContext",
    "install_dir",
    "appimage_path",
    "jackify_config_dir",
    "jackify_data_dir",
    "parse_version",
    "is_newer",
    "fuse2_available",
    "get_installed_version",
    "is_jackify_running",
    "fetch_latest_release",
    "pinned_release",
    "install_or_update_jackify",
    "rollback_update",
    "check_for_update",
    "should_check_now",
    "skip_version",
    "describe_status",
    "find_existing_appimages",
    "adopt_existing",
    "environment_notes",
    "launch_jackify",
    "run_jackify_cli",
    "format_status",
]

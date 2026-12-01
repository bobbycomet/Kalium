"""Wabbajack modlist installs, driven from Kalium.

Kalium does not re-implement Wabbajack's installer. A modlist install has to
reproduce the author's files bit-for-bit (BSA/BA2 rebuilds, DDS texture
transforms, binary patches), so Kalium manages a Wabbajack-compatible *engine*
and runs it, then hands the finished Mod Organizer 2 folder to Kalium's normal
Steam/Proton setup: the same "Windows workflow" Kalium uses for plain MO2.

Engines (separate programs, downloaded from their GitHub releases):

``kalijack``  Kalium's Jackify/Wabbajack compatibility and layering engine. It runs
              Omni-guides' open-source jackify-engine (a Wabbajack fork, GPL-3.0)
              unmodified, so output is Wabbajack-exact. Default. It is not an
              official Jackify product.
``clf3``      Rust, MIT, faster, but its README states BSA/DDS output is
              *not* identical to Wabbajack's. Opt-in.

Jackify also recognizes Kalium's MO2 instances, so either tool can be used on
the same setup.

Engines run as subprocesses; Kalium (MIT) links to none of their code.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

import requests

from kalium import __version__ as KALIUM_VERSION
from kalium.config import AppConfig
from kalium.jackify import _clean_env, is_newer
from kalium.logging_utils import log_info, log_warning

if TYPE_CHECKING:
    from kalium.installers.task import TaskContext

_USER_AGENT = f"Kalium/{KALIUM_VERSION}"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_cfg_lock = threading.Lock()


class WabbajackError(RuntimeError):
    """User-presentable Wabbajack failure."""


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class EngineDef:
    id: str
    name: str
    repo: str
    asset_patterns: tuple[str, ...]
    executable: str
    exact: bool  # reproduces Wabbajack's BSA/DDS output exactly
    note: str


ENGINES: dict[str, EngineDef] = {
    "kalijack": EngineDef(
        id="kalijack",
        name="Kalijack engine",
        repo="Omni-guides/dev-jackify-engine",  # upstream program; Kalium only runs it
        asset_patterns=(
            r"jackify-engine.*linux.*x64.*\.tar\.gz",
            r"jackify-engine.*\.tar\.gz",
            r"jackify-engine.*\.zip",
        ),
        executable="jackify-engine",
        exact=True,
        note="Jackify/Wabbajack compatibility engine, Wabbajack-matched output. Recommended.",
    ),
    "clf3": EngineDef(
        id="clf3",
        name="CLF3",
        repo="SulfurNitride/CLF3",
        asset_patterns=(
            r"clf3.*linux.*x86_64.*\.tar\.gz",
            r"clf3.*\.tar\.gz",
            r"clf3.*\.zip",
        ),
        executable="clf3",
        exact=False,
        note="Faster, but BSA/texture output is not identical to Wabbajack's; some modlists may fail.",
    ),
}
DEFAULT_ENGINE = "kalijack"
# Names used before the rename keep working (config files, scripts).
ENGINE_ALIASES = {"jackify-engine": "kalijack"}


def get_engine(engine_id: Optional[str]) -> EngineDef:
    eid = ENGINE_ALIASES.get(engine_id or "", engine_id) or DEFAULT_ENGINE
    if eid not in ENGINES:
        raise WabbajackError(f"Unknown engine '{eid}' (choose: {', '.join(ENGINES)})")
    return ENGINES[eid]


def engines_dir() -> Path:
    return AppConfig.bin_path() / "wabbajack"


def engine_dir(engine_id: str) -> Path:
    return engines_dir() / engine_id


def _version_file(engine_id: str) -> Path:
    return engine_dir(engine_id) / ".kalium_version"


def engine_path(engine_id: str) -> Optional[Path]:
    """Installed engine executable, or None."""
    eng = get_engine(engine_id)
    root = engine_dir(eng.id)
    if not root.is_dir():
        return None
    for p in sorted(root.rglob(eng.executable)):
        if p.is_file():
            return p
    return None


def engine_version(engine_id: str) -> Optional[str]:
    try:
        v = _version_file(engine_id).read_text(encoding="utf-8").strip()
        return v or None
    except OSError:
        return None


@dataclass
class EngineRelease:
    tag: str
    version: str
    asset_name: str
    url: str
    size: Optional[int] = None


def fetch_engine_release(engine_id: str, timeout: int = 20) -> EngineRelease:
    eng = get_engine(engine_id)
    headers = {"User-Agent": _USER_AGENT, "Accept": "application/vnd.github+json"}
    base = f"https://api.github.com/repos/{eng.repo}/releases"
    try:
        r = requests.get(f"{base}/latest", headers=headers, timeout=timeout)
        if r.status_code == 404:  # repo only publishes pre-releases
            r = requests.get(base, headers=headers, params={"per_page": 5}, timeout=timeout)
            r.raise_for_status()
            lst = r.json()
            if not lst:
                raise WabbajackError(f"{eng.name}: no releases published.")
            data = lst[0]
        else:
            if r.status_code == 403:
                raise WabbajackError("GitHub API rate limit reached; try again later.")
            r.raise_for_status()
            data = r.json()
    except requests.RequestException as e:
        raise WabbajackError(f"Could not reach GitHub for {eng.name}: {e}") from e

    tag = (data.get("tag_name") or "").strip()
    assets = [a for a in data.get("assets") or [] if a.get("browser_download_url")]
    for pat in eng.asset_patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for a in assets:
            if rx.search(a.get("name") or ""):
                return EngineRelease(
                    tag=tag,
                    version=tag.lstrip("vV"),
                    asset_name=a["name"],
                    url=a["browser_download_url"],
                    size=a.get("size"),
                )
    raise WabbajackError(f"{eng.name} release {tag or '?'} has no Linux download asset.")


def _safe_extract(archive: Path, dest: Path) -> None:
    dest = dest.resolve()
    name = archive.name.lower()
    if name.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar")):
        with tarfile.open(archive) as tf:
            for m in tf.getmembers():
                target = (dest / m.name).resolve()
                if dest != target and dest not in target.parents:
                    raise WabbajackError(f"Unsafe path in archive: {m.name}")
                if m.issym() or m.islnk():
                    link = (target.parent / m.linkname).resolve()
                    if dest not in link.parents and link != dest:
                        raise WabbajackError(f"Unsafe link in archive: {m.name}")
            tf.extractall(dest)
    elif name.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for n in zf.namelist():
                target = (dest / n).resolve()
                if dest != target and dest not in target.parents:
                    raise WabbajackError(f"Unsafe path in archive: {n}")
            zf.extractall(dest)
            # zipfile drops the executable bit
            for n in zf.namelist():
                p = dest / n
                if p.is_file():
                    p.chmod(p.stat().st_mode | 0o100)
    else:
        raise WabbajackError(f"Unsupported archive type: {archive.name}")


def install_engine(
    engine_id: Optional[str] = None,
    *,
    ctx: Optional["TaskContext"] = None,
    release: Optional[EngineRelease] = None,
    force: bool = False,
) -> Path:
    """Download + install (or update) an engine. Returns the executable path.

    Shaped for ``InstallWorker`` (``fn(*args, ctx=..., **kw)``). The existing engine
    is replaced only after the new one extracted and its executable was found.
    """
    eng = get_engine(engine_id)

    def status(msg: str) -> None:
        log_info(msg)
        if ctx is not None:
            ctx.set_status(msg)

    status(f"Looking up the latest {eng.name} release…")
    rel = release or fetch_engine_release(eng.id)
    current = engine_version(eng.id)
    exe = engine_path(eng.id)
    if exe and current and not force and not is_newer(rel.version, current):
        status(f"{eng.name} {current} is up to date.")
        return exe

    root = engines_dir()
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{eng.id}-", dir=root))
    try:
        archive = work / rel.asset_name
        status(f"Downloading {eng.name} {rel.version}…")
        try:
            with requests.get(
                rel.url, stream=True, timeout=(10, 30), headers={"User-Agent": _USER_AGENT}
            ) as r:
                r.raise_for_status()
                total = int(r.headers.get("content-length") or rel.size or 0)
                done = 0
                with open(archive, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 256):
                        if ctx is not None and ctx.is_cancelled():
                            raise WabbajackError("Cancelled")
                        f.write(chunk)
                        done += len(chunk)
                        if ctx is not None and total:
                            ctx.set_progress(min(done / total, 1.0))
        except requests.RequestException as e:
            raise WabbajackError(f"Download failed: {e}") from e

        status("Extracting…")
        staged = work / "out"
        staged.mkdir()
        _safe_extract(archive, staged)
        found = next((p for p in sorted(staged.rglob(eng.executable)) if p.is_file()), None)
        if not found:
            raise WabbajackError(f"'{eng.executable}' not found inside {rel.asset_name}.")
        found.chmod(found.stat().st_mode | 0o111)

        dest = engine_dir(eng.id)
        old = None
        if dest.exists():
            old = root / f"{eng.id}.old"
            shutil.rmtree(old, ignore_errors=True)
            os.replace(dest, old)
        try:
            os.replace(staged, dest)
        except OSError:
            if old and old.exists():
                os.replace(old, dest)  # restore
            raise
        _version_file(eng.id).write_text(rel.version + "\n", encoding="utf-8")
        if old:
            shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    exe = engine_path(eng.id)
    if not exe:
        raise WabbajackError(f"{eng.name} installed but its executable was not found.")
    status(f"{eng.name} {rel.version} installed.")
    return exe


@dataclass
class EngineStatus:
    engine: EngineDef
    installed: bool
    version: Optional[str]
    latest: Optional[str] = None
    update_available: bool = False
    error: str = ""


def engine_status(engine_id: Optional[str] = None, *, check: bool = False) -> EngineStatus:
    eng = get_engine(engine_id)
    st = EngineStatus(eng, engine_path(eng.id) is not None, engine_version(eng.id))
    if check:
        try:
            rel = fetch_engine_release(eng.id)
            st.latest = rel.version
            st.update_available = bool(st.version) and is_newer(rel.version, st.version or "0")
        except WabbajackError as e:
            st.error = str(e)
    return st


# ---------------------------------------------------------------------------
# .wabbajack inspection
# ---------------------------------------------------------------------------
# Wabbajack's GameType enum -> Kalium's known-game names (see game_finder.known_games)
GAME_TYPE_NAMES = {
    "Morrowind": "Morrowind",
    "Oblivion": "Oblivion",
    "Fallout3": "Fallout 3",
    "FalloutNewVegas": "Fallout New Vegas",
    "Skyrim": "Skyrim",
    "SkyrimSpecialEdition": "Skyrim Special Edition",
    "SkyrimVR": "Skyrim VR",
    "Fallout4": "Fallout 4",
    "Fallout4VR": "Fallout 4 VR",
    "Enderal": "Enderal",
    "EnderalSpecialEdition": "Enderal Special Edition",
    "Starfield": "Starfield",
    "BaldursGate3": "Baldur's Gate 3",
    "Cyberpunk2077": "Cyberpunk 2077",
    "Witcher3": "The Witcher 3",
}

# Some modlists serialize enum names differently or include a namespace/type
# suffix. Keep the mapping authoritative, but normalize common variants before
# giving up on a modlist's base game.
GAME_TYPE_ALIASES = {
    "elderscrollsvskyrim": "Skyrim",
    "elderscrollsvskyrimspecialedition": "Skyrim Special Edition",
    "elderscrollsvskyrimvr": "Skyrim VR",
    "fallout4vr": "Fallout 4 VR",
    "falloutnewvegas": "Fallout New Vegas",
    "thewitcher3wildhunt": "The Witcher 3",
    "baldursgate3": "Baldur's Gate 3",
}


def normalize_game_type(game_type: str) -> Optional[str]:
    raw = str(game_type or "").strip()
    if not raw:
        return None
    if raw in GAME_TYPE_NAMES:
        return GAME_TYPE_NAMES[raw]
    key = re.sub(r"[^a-z0-9]", "", raw.lower())
    if key in GAME_TYPE_ALIASES:
        return GAME_TYPE_ALIASES[key]
    suffix = raw.split(".")[-1].split("+")[-1].strip()
    if suffix in GAME_TYPE_NAMES:
        return GAME_TYPE_NAMES[suffix]
    return None


@dataclass
class ModlistInfo:
    path: Path
    name: str
    author: str
    version: str
    game_type: str
    game_name: Optional[str]
    description: str
    website: str
    nsfw: bool
    archive_count: int
    download_size: int
    sources: dict[str, int] = field(default_factory=dict)

    @property
    def nexus_archives(self) -> int:
        return self.sources.get("Nexus", 0)

    @property
    def manual_archives(self) -> int:
        return self.sources.get("Manual", 0)


def _source_label(state_type: str) -> str:
    base = (state_type or "").split(",")[0].strip()
    base = base.replace("Downloader", "").replace("+State", "").strip(".")
    base = base.split(".")[-1].split("+")[0]
    return {"NexusDownloader": "Nexus"}.get(base, base or "Unknown") if base else "Unknown"


def read_modlist_info(path: Path | str) -> ModlistInfo:
    """Read the manifest of a ``.wabbajack`` file (a zip with a ``modlist`` JSON)."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise WabbajackError(f"Not a file: {p}")
    try:
        with zipfile.ZipFile(p) as zf:
            with zf.open("modlist") as fh:
                data = json.load(fh)
    except (zipfile.BadZipFile, KeyError, ValueError) as e:
        raise WabbajackError(f"{p.name} is not a valid .wabbajack file ({e}).") from e

    archives = data.get("Archives") or []
    sources: dict[str, int] = {}
    for a in archives:
        if not isinstance(a, dict):
            continue
        state = a.get("State")
        state_type = state.get("$type", "") if isinstance(state, dict) else ""
        label = _source_label(state_type)
        sources[label] = sources.get(label, 0) + 1
    game_type = str(data.get("GameType") or "")
    game_name = normalize_game_type(game_type)
    return ModlistInfo(
        path=p,
        name=str(data.get("Name") or p.stem),
        author=str(data.get("Author") or ""),
        version=str(data.get("Version") or ""),
        game_type=game_type,
        game_name=game_name,
        description=str(data.get("Description") or ""),
        website=str(data.get("Website") or ""),
        nsfw=bool(data.get("IsNSFW")),
        archive_count=len(archives),
        download_size=sum(
            int(a.get("Size") or 0)
            if isinstance(a, dict) and str(a.get("Size") or "").strip().isdigit()
            else 0
            for a in archives
        ),
        sources=sources,
    )


def human_size(n: int) -> str:
    x = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if x < 1024 or unit == "TiB":
            return f"{x:.0f} {unit}" if unit == "B" else f"{x:.1f} {unit}"
        x /= 1024
    return f"{n} B"


def find_game_dir(info: ModlistInfo) -> Optional[tuple[str, Path]]:
    """Locate the modlist's vanilla game via Kalium's game finder (Steam/Heroic/Bottles)."""
    if not info.game_name:
        return None
    try:
        from kalium.game_finder import detect_all_games
        from kalium.game_finder.known_games import find_by_name, find_by_title

        for g in detect_all_games().games:
            if not Path(g.install_path).is_dir():
                continue
            known = find_by_name(g.name) or find_by_title(g.name)
            if known and known.name.lower() == info.game_name.lower():
                return known.name, Path(g.install_path)
            if g.name.lower() == info.game_name.lower():
                return g.name, Path(g.install_path)
    except Exception as e:
        log_warning(f"Game detection failed: {e}")
    return None


# ---------------------------------------------------------------------------
# Running an install
# ---------------------------------------------------------------------------
@dataclass
class ManualDownload:
    file_name: str
    url: str
    size: Optional[int] = None
    mod_name: str = ""

    @classmethod
    def from_event(cls, ev: dict) -> "ManualDownload":
        return cls(
            file_name=str(ev.get("file_name") or ev.get("name") or "?"),
            url=str(ev.get("nexus_url") or ev.get("download_url") or ev.get("url") or ""),
            size=ev.get("expected_size"),
            mod_name=str(ev.get("mod_name") or ""),
        )


@dataclass
class InstallResult:
    install_dir: Path
    downloads_dir: Path
    engine: str
    manual_downloads: int = 0
    mo2_dir: Optional[Path] = None
    steam_app_id: Optional[int] = None
    prefix_path: Optional[Path] = None


def build_install_command(
    engine_id: str,
    exe: Path | str,
    wabbajack: Path,
    downloads: Path,
    output: Path,
    game_dir: Optional[Path] = None,
) -> list[str]:
    """Engine command lines, as used by Jackify (engine_invoker.build_install_command)."""
    if engine_id == "clf3":
        # clf3 install --jackify [--game DIR] <WABBAJACK> <DOWNLOADS> <OUTPUT>
        cmd = [str(exe), "install", "--jackify"]
        if game_dir:
            cmd += ["--game", str(game_dir)]
        return cmd + [str(wabbajack), str(downloads), str(output)]
    cmd = [str(exe), "install", "--show-file-progress", "-w", str(wabbajack), "-o", str(output), "-d", str(downloads)]
    if game_dir:
        cmd += ["-g", str(game_dir)]
    return cmd


def find_mo2_dir(install_dir: Path) -> Optional[Path]:
    """Folder holding ModOrganizer.exe inside a freshly installed modlist (depth <= 2)."""
    if (install_dir / "ModOrganizer.exe").is_file():
        return install_dir
    for sub in sorted(p for p in install_dir.iterdir() if p.is_dir()) if install_dir.is_dir() else []:
        if (sub / "ModOrganizer.exe").is_file():
            return sub
        for sub2 in sorted(p for p in sub.iterdir() if p.is_dir()):
            if (sub2 / "ModOrganizer.exe").is_file():
                return sub2
    return None


def _raise_fd_limit() -> None:
    """Engines open huge numbers of files; 'too many open files' is a known failure."""
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = hard if hard != resource.RLIM_INFINITY else 1048576
        if soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ImportError, ValueError, OSError):
        pass


def preflight(info: ModlistInfo, cfg: AppConfig, downloads: Path, output: Path) -> list[str]:
    """Problems worth showing before a multi-hour, multi-hundred-GB install."""
    warnings: list[str] = []
    if info.nexus_archives and not cfg.nexus_api_key:
        raise WabbajackError(
            f"'{info.name}' downloads {info.nexus_archives} files from Nexus Mods. "
            "Set your Nexus API key first (Kalium Settings, or config nexus_api_key)."
        )
    for label, d in (("downloads", downloads), ("install", output)):
        probe = d
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            free = shutil.disk_usage(probe).free
        except OSError:
            continue
        need = info.download_size if label == "downloads" else int(info.download_size * 1.0)
        if same_fs(downloads, output):
            need = info.download_size * 2
        if free < need:
            warnings.append(
                f"Only {human_size(free)} free for {label} ({probe}); this modlist needs roughly {human_size(need)}."
            )
    if info.manual_archives:
        warnings.append(f"{info.manual_archives} file(s) must be downloaded manually in your browser.")
    return warnings


def same_fs(a: Path, b: Path) -> bool:
    def anchor(p: Path) -> Path:
        while not p.exists() and p != p.parent:
            p = p.parent
        return p

    try:
        return os.stat(anchor(a)).st_dev == os.stat(anchor(b)).st_dev
    except OSError:
        return False


def run_engine_install(
    cfg: AppConfig,
    wabbajack: Path,
    downloads: Path,
    output: Path,
    *,
    engine_id: Optional[str] = None,
    game_dir: Optional[Path] = None,
    ctx: Optional["TaskContext"] = None,
    manual_cb: Optional[Callable[[list[ManualDownload]], bool]] = None,
) -> int:
    """Run the engine. Returns number of manual downloads handled.

    ``manual_cb(items)`` is called when the engine lists files that must be fetched in
    a browser; return True once they are in the downloads folder (Kalium then tells the
    engine to continue) or False to abort.
    """
    eng = get_engine(engine_id or cfg.wabbajack_engine)
    exe = engine_path(eng.id)
    if not exe:
        raise WabbajackError(f"{eng.name} is not installed yet (kalium wabbajack engine install).")

    downloads.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    cmd = build_install_command(eng.id, exe, wabbajack, downloads, output, game_dir)
    env = _clean_env()
    env.update({"DOTNET_SYSTEM_GLOBALIZATION_INVARIANT": "1", "NO_COLOR": "1"})
    if cfg.nexus_api_key:
        env["NEXUS_API_KEY"] = cfg.nexus_api_key
    log_info("Wabbajack engine command: " + " ".join(cmd))

    def say(msg: str) -> None:
        if ctx is not None:
            ctx.log(msg)

    proc = subprocess.Popen(
        cmd,
        env=env,
        cwd=str(output),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        preexec_fn=_raise_fd_limit,
    )

    state = {"manual_items": [], "manual_total": 0, "premium_warned": False, "tail": []}
    lock = threading.Lock()
    manual_event = threading.Event()  # set when a manual-download list is complete
    cancelled = {"v": False}

    def remember(line: str) -> None:
        with lock:
            state["tail"].append(line)
            del state["tail"][:-40]

    def handle(line: str) -> None:
        line = _ANSI_RE.sub("", line).rstrip("\r\n")
        if not line.strip():
            return
        if line.lstrip().startswith("{"):
            try:
                ev = json.loads(line)
            except ValueError:
                ev = None
            if isinstance(ev, dict) and ev.get("event"):
                kind = ev["event"]
                if kind == "manual_download_required":
                    with lock:
                        state["manual_items"].append(ManualDownload.from_event(ev))
                elif kind == "manual_download_list_complete":
                    manual_event.set()
                elif kind == "manual_download_phase_complete":
                    say("Manual downloads complete.")
                return
            # engine progress/log JSON (e.g. CLF3): keep it readable
            if isinstance(ev, dict):
                msg = ev.get("message") or ev.get("msg")
                if msg:
                    line = str(msg)
                else:
                    return
        remember(line)
        low = line.lower()
        if not state["premium_warned"] and "premium" in low and "nexus" in low:
            state["premium_warned"] = True
            say("Note: Nexus Premium is required for automatic Nexus downloads; others will be listed for manual download.")
        say(line)
        if ctx is not None and len(line) < 200:
            ctx.set_status(line.strip())

    def pump(stream) -> None:
        for raw in iter(stream.readline, b""):
            handle(raw.decode("utf-8", "replace"))

    readers = [threading.Thread(target=pump, args=(s,), daemon=True) for s in (proc.stdout, proc.stderr)]
    for t in readers:
        t.start()

    def kill() -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            return
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass

    manual_handled = 0
    try:
        while proc.poll() is None:
            if ctx is not None and ctx.is_cancelled():
                cancelled["v"] = True
                kill()
                break
            if manual_event.wait(0.25):
                manual_event.clear()
                with lock:
                    items = list(state["manual_items"])
                    state["manual_items"].clear()
                if items:
                    manual_handled += len(items)
                    ok = manual_cb(items) if manual_cb else False
                    if not ok:
                        cancelled["v"] = True
                        kill()
                        raise WabbajackError(
                            f"{len(items)} file(s) need a manual download; install stopped."
                        )
                    try:
                        proc.stdin.write(b'{"command":"continue"}\n')
                        proc.stdin.flush()
                    except (OSError, ValueError):
                        pass
    finally:
        for t in readers:
            t.join(timeout=3)
        if proc.poll() is None:
            kill()

    if cancelled["v"]:
        raise WabbajackError("Cancelled")
    rc = proc.returncode
    if rc != 0:
        with lock:
            tail = [ln for ln in state["tail"] if ln.strip()][-6:]
        hint = "\n".join(tail[-3:]) if tail else "no output"
        extra = ""
        if any("too many open files" in ln.lower() for ln in tail):
            extra = "\nRaise your open-file limit (ulimit -n) and retry."
        raise WabbajackError(f"{eng.name} exited with code {rc}.\n{hint}{extra}")
    return manual_handled


def install_modlist(
    cfg: AppConfig,
    wabbajack: Path | str,
    downloads: Path | str,
    output: Path | str,
    *,
    ctx: Optional["TaskContext"] = None,
    engine_id: Optional[str] = None,
    game_dir: Optional[Path | str] = None,
    manual_cb: Optional[Callable[[list[ManualDownload]], bool]] = None,
    attach: bool = True,
    instance_name: Optional[str] = None,
    proton=None,
) -> InstallResult:
    """Install a modlist, then (optionally) attach its MO2 to Steam/Proton via Kalium.

    Signature is shaped for ``InstallWorker``.
    """
    wj = Path(wabbajack).expanduser()
    dl = Path(downloads).expanduser()
    out = Path(output).expanduser()
    info = read_modlist_info(wj)
    eng = get_engine(engine_id or cfg.wabbajack_engine)

    for w in preflight(info, cfg, dl, out):
        if ctx is not None:
            ctx.log(f"Warning: {w}")

    gd = Path(game_dir).expanduser() if game_dir else None
    found_game: Optional[tuple[str, Path]] = None
    if gd is None:
        found_game = find_game_dir(info)
        if found_game:
            gd = found_game[1]
            if ctx is not None:
                ctx.log(f"Detected {found_game[0]} at {gd}")
        elif ctx is not None:
            ctx.log(
                f"Could not auto-detect {info.game_name or info.game_type or 'the game'}; "
                "the engine will try its own detection."
            )

    if ctx is not None:
        ctx.set_status(f"Installing {info.name} {info.version} with {eng.name}…")
    manual = run_engine_install(
        cfg, wj, dl, out, engine_id=eng.id, game_dir=gd, ctx=ctx, manual_cb=manual_cb
    )
    result = InstallResult(install_dir=out, downloads_dir=dl, engine=eng.id, manual_downloads=manual)
    result.mo2_dir = find_mo2_dir(out)

    if attach:
        if not result.mo2_dir:
            raise WabbajackError(
                f"Install finished but no ModOrganizer.exe was found under {out}; "
                "cannot create the Steam shortcut."
            )
        from kalium.installers.mo2 import setup_existing_mo2
        from kalium.steam import find_steam_protons

        if proton is None:
            protons = find_steam_protons()
            if not protons:
                raise WabbajackError("No Proton 10+ found; install GE-Proton and retry the Steam setup.")
            proton = protons[0]
        if ctx is not None:
            ctx.set_status("Creating the Steam shortcut and Proton prefix…")
        res = setup_existing_mo2(
            instance_name or info.name,
            result.mo2_dir,
            proton,
            ctx,
            game_name=info.game_name if gd else None,
            game_path=gd,
        )
        result.steam_app_id = res.app_id
        result.prefix_path = res.prefix_path
    return result


__all__ = [
    "WabbajackError",
    "EngineDef",
    "ENGINES",
    "DEFAULT_ENGINE",
    "get_engine",
    "engine_path",
    "engine_version",
    "fetch_engine_release",
    "install_engine",
    "engine_status",
    "ModlistInfo",
    "read_modlist_info",
    "human_size",
    "find_game_dir",
    "ManualDownload",
    "InstallResult",
    "build_install_command",
    "find_mo2_dir",
    "preflight",
    "run_engine_install",
    "install_modlist",
]

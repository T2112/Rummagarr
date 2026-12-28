"""Find leftover complete-folder files that Lidarr already imported.

A file is a candidate only when every check agrees. Anything unsure is kept.
Removal is a separate step: the worker must be stopped or paused, Lidarr
evidence is read again, and files go to the Recycle Bin when it is
available. Mapped drives without a Recycle Bin need an explicit permanent
delete.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from lidarr_client import LidarrClient, LidarrUnreachable
from match import AUDIO_EXT, LOSSLESS_EXT, rank_from_quality_name
from recycle import (
    RECYCLE_UNAVAILABLE,
    RecycleError,
    contained_in_root,
    recycle_bin_available,
    recycle_file,
    recycle_precheck,
)
from worker import safe_name

log = logging.getLogger("rummagarr")

SCAN_TTL_SECONDS = 30 * 60
RECENT_WRITE_SECONDS = 15 * 60
REMOVAL_CACHE_SECONDS = 3 * 60
SIDECAR_EXT = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".bmp",
    ".webp",
    ".nfo",
    ".lrc",
    ".txt",
    ".cue",
    ".log",
    ".m3u",
    ".m3u8",
    ".sfv",
    ".md5",
    ".accurip",
}
_ACTIVE_JOB = {"downloading", "staged"}
_BUSY_STEPS = {"queued", "downloading", "converting"}
_ACTIVE_COMMAND_STATUS = {"queued", "started", "running"}
# Known read-only / metadata / housekeeping commands. Anything else that is
# queued or running is treated as file work and protects Complete.
_SAFE_COMMANDS = {
    "refreshartist",
    "refreshalbum",
    "artistsearch",
    "albumsearch",
    "missingalbumsearch",
    "cutoffunmetalbumsearch",
    "rsssync",
    "applicationupdatecheck",
    "applicationupdate",
    "messagingcleanup",
    "housekeeping",
    "backup",
    "checkhealth",
    "cleanuprecyclebin",
    "importlistsync",
    "clearblocklist",
    "clearlog",
    "deleteupdatefiles",
}
_PROGRESS_INTERVAL = 0.25
_YIELD_EVERY = 25
# pausedUP is a finished download still waiting for Lidarr to move it.
# Any grab row that is still in the bridge database, except an unused offer,
# is unfinished work.
_MB_TRACK = "musicbrainz_trackid"
_MB_RELEASE = "musicbrainz_albumid"
_MB_GROUP = "musicbrainz_releasegroupid"
_ID3_TXXX = {
    "musicbrainz track id": _MB_TRACK,
    "musicbrainz album id": _MB_RELEASE,
    "musicbrainz release group id": _MB_GROUP,
}


class CleanupError(RuntimeError):
    """Scan or removal cannot proceed."""


class CleanupCancelled(CleanupError):
    """The scan was cancelled."""


@dataclass
class FileStat:
    size: int
    mtime: float
    ctime: float


@dataclass
class TagIds:
    recording_ids: set[str] = field(default_factory=set)
    track_ids: set[str] = field(default_factory=set)
    release_ids: set[str] = field(default_factory=set)
    group_ids: set[str] = field(default_factory=set)
    disagree: bool = False


@dataclass
class CleanupItem:
    path: Path
    folder: Path
    group: str
    kind: str
    candidate: bool
    checked: bool
    artist: str = ""
    album: str = ""
    reason: str = ""
    quality: str = ""
    size: int = 0
    stat: FileStat | None = None
    album_ids: dict[str, int] = field(default_factory=dict)
    library_paths: dict[str, str] = field(default_factory=dict)
    track_ids: dict[str, int] = field(default_factory=dict)


@dataclass
class ScanResult:
    started_at: float
    root: Path
    items: list[CleanupItem] = field(default_factory=list)
    error: str = ""
    cancelled: bool = False
    reclaimable: int = 0
    delete_mode: str = "recycle"
    finished_at: float | None = None

    def expired(self, now: float | None = None) -> bool:
        stamp = time.time() if now is None else now
        anchor = self.finished_at if self.finished_at is not None else self.started_at
        return (stamp - anchor) > SCAN_TTL_SECONDS


@dataclass
class RemovalResult:
    recycled: list[Path] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    error: str = ""
    stopped: bool = False
    delete_mode: str = "recycle"


def format_size(num: int) -> str:
    try:
        raw = int(num or 0)
    except (TypeError, ValueError):
        raw = 0
    if raw <= 0:
        return "0 B"
    value = float(raw)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{raw} B"


def _fold_path(path: str | Path) -> str:
    text = str(path or "").replace("/", "\\").rstrip("\\")
    return os.path.normcase(text)


def _lexical_norm(path: str | Path) -> str:
    text = os.path.normpath(str(path or ""))
    return os.path.normcase(text).replace("/", "\\").rstrip("\\")


def _lexical_overlap(left: str | Path, right: str | Path) -> bool:
    a = _lexical_norm(left)
    b = _lexical_norm(right)
    if not a or not b:
        return False
    if a == b:
        return True
    return a.startswith(b + "\\") or b.startswith(a + "\\")


def _lexical_inside(path: str | Path, root: str | Path) -> bool:
    a = _lexical_norm(path)
    b = _lexical_norm(root)
    return bool(a and b and (a == b or a.startswith(b + "\\")))


def _paths_equal(left: str | Path, right: str | Path) -> bool:
    if not left or not right:
        return False
    if _fold_path(left) == _fold_path(right):
        return True
    try:
        return Path(os.path.realpath(left)) == Path(os.path.realpath(right))
    except OSError:
        return False


_REALPATH_DIR_CACHE: dict[str, str] = {}


def cached_realpath(path: str | Path) -> str:
    """Resolve the full path, including a symlink target, and reuse the result."""
    text = str(path)
    cached = _REALPATH_DIR_CACHE.get(text)
    if cached is not None:
        return cached
    try:
        resolved = os.path.realpath(text)
    except OSError:
        resolved = text
    _REALPATH_DIR_CACHE[text] = resolved
    return resolved


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        Path(cached_realpath(path)).relative_to(Path(cached_realpath(root)))
        return True
    except (ValueError, OSError):
        try:
            Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(root)))
            return True
        except (ValueError, OSError):
            return False


def _overlap(left: Path, right: Path) -> bool:
    a = _fold_path(left)
    b = _fold_path(right)
    if not a or not b:
        return False
    if a == b:
        return True
    sep = "\\"
    if a.startswith(b + sep) or b.startswith(a + sep):
        return True
    try:
        return _is_relative_to(Path(left), Path(right)) or _is_relative_to(Path(right), Path(left))
    except OSError:
        return False


def map_under(local_path: Path, complete_dir: Path, remote_root: str) -> str:
    """complete_dir prefix replaced with remote_root. Local path when remote is blank."""
    remote = (remote_root or "").strip()
    local_path = Path(local_path)
    if not remote:
        return str(local_path)
    try:
        rel = local_path.resolve().relative_to(Path(complete_dir).resolve())
    except (ValueError, OSError):
        try:
            rel = Path(os.path.abspath(local_path)).relative_to(Path(os.path.abspath(complete_dir)))
        except ValueError:
            return str(local_path)
    windows = "\\" in remote or (len(remote) >= 2 and remote[1] == ":")
    if windows:
        base = remote.replace("/", "\\").rstrip("\\")
        tail = "\\".join(rel.parts)
        return f"{base}\\{tail}" if tail else base
    base = remote.rstrip("/")
    tail = "/".join(rel.parts)
    return f"{base}/{tail}" if tail else base


def reverse_map(remote_path: str, complete_dir: Path, remote_root: str) -> Path | None:
    """Turn a Lidarr or bridge path back into a path under complete_dir."""
    text = (remote_path or "").strip()
    if not text:
        return None
    remote = (remote_root or "").strip()
    if remote:
        left = _fold_path(text)
        base = _fold_path(remote)
        if left == base:
            return Path(complete_dir)
        prefix = base + "\\"
        if left.startswith(prefix):
            tail = text.replace("/", "\\")[len(remote.replace("/", "\\").rstrip("\\")) :].lstrip("\\")
            return Path(complete_dir).joinpath(*[part for part in tail.split("\\") if part])
    candidate = Path(text)
    if _is_relative_to(candidate, Path(complete_dir)) or _paths_equal(candidate, complete_dir):
        return candidate
    return None


def file_stat(path: Path) -> FileStat | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return FileStat(size=int(st.st_size), mtime=float(st.st_mtime), ctime=float(st.st_ctime))


def recently_written(path: Path, *, now: float | None = None, window: float = RECENT_WRITE_SECONDS) -> bool:
    stamp = file_stat(path)
    if stamp is None:
        return True
    current = time.time() if now is None else now
    newest = max(stamp.mtime, stamp.ctime)
    return (current - newest) < window


def _first_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        for item in value:
            text = _first_text(item)
            if text:
                return text
        return ""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8").strip()
        except UnicodeDecodeError:
            return value.decode("latin-1", errors="ignore").strip()
    return str(value).strip()


def _add_id(bucket: set[str], value: Any) -> None:
    if isinstance(value, (list, tuple)):
        for item in value:
            _add_id(bucket, item)
        return
    text = _first_text(value)
    if text:
        bucket.add(text.casefold())


def read_tag_ids(path: Path) -> TagIds:
    """Raw MusicBrainz ids. Never uses mutagen's easy interface."""
    ids = TagIds()
    ext = path.suffix.lower()
    try:
        if ext == ".flac":
            _read_vorbis(path, ids, kind="flac")
        elif ext in {".ogg", ".opus"}:
            _read_vorbis(path, ids, kind="ogg" if ext == ".ogg" else "opus")
        elif ext == ".mp3":
            _read_id3(path, ids)
        elif ext in {".m4a", ".mp4", ".alac"}:
            _read_mp4(path, ids)
    except Exception:
        log.info("Could not read tags on %s", path.name)
        return TagIds()
    recording = set(ids.recording_ids)
    tracks = set(ids.track_ids)
    if len(recording) > 1 or len(tracks) > 1:
        ids.disagree = True
    if recording and tracks and recording != tracks:
        # UFID is a recording id. A different TXXX track id is a disagreement.
        if not tracks.issubset(recording) and not recording.issubset(tracks):
            ids.disagree = True
    if len(ids.release_ids) > 1 or len(ids.group_ids) > 1:
        ids.disagree = True
    return ids


def _read_vorbis(path: Path, ids: TagIds, *, kind: str) -> None:
    if kind == "flac":
        from mutagen.flac import FLAC

        audio = FLAC(path)
    elif kind == "opus":
        from mutagen.oggopus import OggOpus

        audio = OggOpus(path)
    else:
        from mutagen.oggvorbis import OggVorbis

        audio = OggVorbis(path)
    tags = audio.tags
    if tags is None:
        return
    for key in list(tags.keys()):
        folded = str(key).casefold()
        values = tags.get(key)
        if folded == "musicbrainz_trackid":
            _add_id(ids.recording_ids, values)
        elif folded == "musicbrainz_releasetrackid":
            _add_id(ids.track_ids, values)
        elif folded == "musicbrainz_albumid":
            _add_id(ids.release_ids, values)
        elif folded == "musicbrainz_releasegroupid":
            _add_id(ids.group_ids, values)


def _read_id3(path: Path, ids: TagIds) -> None:
    from mutagen.id3 import ID3, ID3NoHeaderError

    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        return
    for frame in tags.values():
        name = frame.__class__.__name__
        if name == "TXXX":
            desc = str(getattr(frame, "desc", "") or "").casefold()
            mapped = _ID3_TXXX.get(desc)
            if mapped == _MB_TRACK:
                _add_id(ids.recording_ids, getattr(frame, "text", None))
            elif mapped == _MB_RELEASE:
                _add_id(ids.release_ids, getattr(frame, "text", None))
            elif mapped == _MB_GROUP:
                _add_id(ids.group_ids, getattr(frame, "text", None))
            elif desc == "musicbrainz release track id":
                _add_id(ids.track_ids, getattr(frame, "text", None))
        elif name == "UFID":
            owner = str(getattr(frame, "owner", "") or "").casefold()
            if owner == "http://musicbrainz.org":
                data = getattr(frame, "data", b"")
                _add_id(ids.recording_ids, data)


def _read_mp4(path: Path, ids: TagIds) -> None:
    from mutagen.mp4 import MP4

    audio = MP4(path)
    prefix = "----:com.apple.itunes:"
    for key in list(audio.keys()):
        folded = str(key).casefold()
        if not folded.startswith(prefix):
            continue
        name = folded[len(prefix) :]
        values = audio.get(key)
        if name == "musicbrainz track id":
            _add_id(ids.recording_ids, values)
        elif name == "musicbrainz album id":
            _add_id(ids.release_ids, values)
        elif name == "musicbrainz release group id":
            _add_id(ids.group_ids, values)
        elif name == "musicbrainz release track id":
            _add_id(ids.track_ids, values)


def leftover_quality_rank(path: Path) -> tuple[int | None, str]:
    ext = path.suffix.lower().lstrip(".")
    label = ext.upper() or "?"
    try:
        if ext == "flac":
            from mutagen.flac import FLAC

            info = FLAC(path).info
            bits = int(getattr(info, "bits_per_sample", 0) or 0)
            return 100, f"FLAC {bits}-bit" if bits else "FLAC"
        if ext in LOSSLESS_EXT:
            return 100, label
        if ext == "mp3":
            from mutagen.mp3 import MP3

            info = MP3(path).info
            bitrate = int(getattr(info, "bitrate", 0) or 0) // 1000
            if bitrate <= 0:
                return None, "MP3"
            if bitrate >= 320:
                return 60, f"MP3 {bitrate}"
            if bitrate >= 256:
                return 50, f"MP3 {bitrate}"
            if bitrate >= 192:
                return 40, f"MP3 {bitrate}"
            if bitrate >= 160:
                return 30, f"MP3 {bitrate}"
            if bitrate >= 128:
                return 20, f"MP3 {bitrate}"
            return 10, f"MP3 {bitrate}"
        if ext in {"m4a", "aac", "ogg", "opus"}:
            return 40, label
    except Exception:
        return None, label
    return None, label


def library_quality_rank(track_file: dict | None) -> tuple[int | None, str]:
    if not isinstance(track_file, dict):
        return None, ""
    quality = track_file.get("quality") if isinstance(track_file.get("quality"), dict) else {}
    inner = quality.get("quality") if isinstance(quality.get("quality"), dict) else quality
    name = str((inner or {}).get("name") or quality.get("name") or "")
    rank = rank_from_quality_name(name) if name else 0
    media = track_file.get("mediaInfo") if isinstance(track_file.get("mediaInfo"), dict) else {}
    bitrate = str(media.get("audioBitRate") or "")
    path = str(track_file.get("path") or "")
    ext = Path(path).suffix.lower().lstrip(".")
    if ext in LOSSLESS_EXT or "flac" in name.casefold() or "lossless" in name.casefold():
        return 100, name or ext.upper() or "Lossless"
    if rank:
        return rank, name
    digits = "".join(ch for ch in bitrate if ch.isdigit())
    if ext == "mp3" and digits:
        rate = int(digits)
        if rate >= 320:
            return 60, name or f"MP3 {rate}"
        if rate >= 256:
            return 50, name or f"MP3 {rate}"
        if rate >= 192:
            return 40, name or f"MP3 {rate}"
        return 20, name or f"MP3 {rate}"
    if name:
        return None, name
    return None, ext.upper()


def quality_keeps_leftover(leftover: Path, track_file: dict | None) -> tuple[bool, str]:
    """Keep when leftover is higher quality, or quality cannot be compared."""
    left_rank, left_label = leftover_quality_rank(leftover)
    lib_rank, lib_label = library_quality_rank(track_file)
    shown = f"{left_label} vs {lib_label}".strip(" vs")
    if left_rank is None or lib_rank is None:
        return True, shown or "quality unknown"
    if left_rank > lib_rank:
        return True, shown
    return False, shown


def lidarr_instances_from(cfg) -> list[dict]:
    rows = list(getattr(cfg, "lidarr_instances", None) or [])
    cleaned = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        key = str(item.get("api_key") or "").strip()
        if not url or not key:
            continue
        cleaned.append(
            {
                "name": str(item.get("name") or "Home").strip() or "Home",
                "url": url,
                "api_key": key,
                "scan_path": str(item.get("scan_path") or getattr(cfg, "lidarr_scan_path", "") or ""),
            }
        )
    if cleaned:
        return cleaned
    return [
        {
            "name": "Home",
            "url": str(getattr(cfg, "lidarr_url", "") or ""),
            "api_key": str(getattr(cfg, "lidarr_api_key", "") or ""),
            "scan_path": str(getattr(cfg, "lidarr_scan_path", "") or ""),
        }
    ]


def bridge_db_path(cfg) -> Path:
    state = Path(getattr(cfg, "state_db"))
    return state.with_name(state.stem + "-bridge.sqlite3")


def read_bridge_grabs(cfg) -> tuple[list[dict] | None, str]:
    """None, reason when the bridge DB must be readable and is not."""
    path = bridge_db_path(cfg)
    enabled = bool(getattr(cfg, "bridge_enabled", False))
    exists = path.is_file()
    if not enabled and not exists:
        return [], ""
    if not exists:
        return None, "Bridge database is missing"
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = []
            for digest, payload, _torrent in db.execute("SELECT hash, payload, torrent FROM bridge_grabs"):
                data = json.loads(payload)
                if isinstance(data, dict):
                    data.setdefault("hash", digest)
                    rows.append(data)
            return rows, ""
        finally:
            db.close()
    except Exception:
        log.exception("Could not read the bridge database")
        return None, "Bridge database cannot be read"


def unfinished_grabs(rows: list[dict]) -> list[dict]:
    """Grab rows still on disk. Offered rows were never downloaded."""
    found = []
    for row in rows:
        state = str(row.get("state") or "").casefold()
        if state in {"", "offered"}:
            continue
        found.append(row)
    return found


def _folder_protected_by_name(folder_name: str, artist: str, album: str) -> bool:
    name = (folder_name or "").casefold()
    base = f"{safe_name(artist)} - {safe_name(album)}".casefold()
    if not base.strip(" -"):
        return False
    return name == base or name.startswith(base + " (")


def protected_folder_names(store) -> set[str]:
    names: set[str] = set()
    jobs = {int(row["album_id"]): row for row in store.list_jobs() if row.get("album_id") is not None}
    for row in store.list_jobs():
        if str(row.get("status") or "") not in _ACTIVE_JOB:
            continue
        artist = str(row.get("artist") or "")
        album = str(row.get("title") or "")
        names.add(f"{safe_name(artist)} - {safe_name(album)}".casefold())
    for row in store.list_track_jobs():
        if str(row.get("status") or "") not in _ACTIVE_JOB:
            continue
        artist = str(row.get("artist") or "")
        album_id = row.get("album_id")
        album_row = jobs.get(int(album_id)) if album_id not in {None, ""} else None
        if album_row and album_row.get("title"):
            album = str(album_row.get("title") or "")
            names.add(f"{safe_name(artist)} - {safe_name(album)}".casefold())
        else:
            names.add(f"{safe_name(artist)} - ".casefold())
    return names


def folder_is_protected(folder: Path, names: set[str]) -> bool:
    label = folder.name.casefold()
    if label in names:
        return True
    for name in names:
        if name.endswith(" - ") and label.startswith(name):
            return True
        if label.startswith(name + " ("):
            return True
    return False


def album_folder_for(path: Path, root: Path) -> Path:
    """Top-level album folder under complete_dir, or under Review."""
    try:
        rel = Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(root)))
    except ValueError:
        return Path(path).parent
    parts = rel.parts
    if not parts:
        return Path(root)
    if parts[0].casefold() == "review":
        if len(parts) >= 2:
            return Path(root) / parts[0] / parts[1]
        return Path(root) / parts[0]
    return Path(root) / parts[0]


def library_inside_scan_root(library_path: str, cfg, extra_roots: list[str] | None = None) -> bool:
    """True when a Lidarr library file sits in the imports folder."""
    text = (library_path or "").strip()
    if not text:
        return False
    root = Path(cfg.complete_dir)
    forms = [text]
    scan_roots = [str(getattr(cfg, "lidarr_scan_path", "") or "")]
    for instance in getattr(cfg, "lidarr_instances", None) or []:
        if isinstance(instance, dict):
            scan_roots.append(str(instance.get("scan_path") or ""))
    remote = str(getattr(cfg, "bridge_remote_path", "") or "")
    mapped_roots = [item for item in scan_roots if item] + ([remote] if remote else [])
    for mapped_root in mapped_roots:
        local = reverse_map(text, root, mapped_root)
        if local is not None:
            forms.append(str(local))
    root_fold = _fold_path(root)
    mapped_folds = [_fold_path(item) for item in mapped_roots]
    for form in forms:
        folded = _fold_path(form)
        if folded == root_fold or (root_fold and folded.startswith(root_fold + "\\")):
            return True
        for mapped_fold in mapped_folds:
            if mapped_fold and (folded == mapped_fold or folded.startswith(mapped_fold + "\\")):
                return True
        try:
            if _is_relative_to(Path(form), root) or _paths_equal(form, root):
                return True
        except OSError:
            continue
        for extra in extra_roots or []:
            extra_text = str(extra or "").strip()
            if not extra_text or not _overlap(Path(extra_text), root):
                continue
            extra_fold = _fold_path(extra_text)
            if folded == extra_fold or folded.startswith(extra_fold + "\\"):
                return True
            try:
                if _is_relative_to(Path(form), Path(extra_text)) or _paths_equal(form, extra_text):
                    return True
            except OSError:
                continue
    return False


def worker_holds_scan_root(worker) -> bool:
    thread = getattr(worker, "_import_thread", None)
    if thread is not None and thread.is_alive():
        return True
    if getattr(worker, "_import_armed", False):
        return True
    if getattr(worker, "_import_artists", None):
        return True
    if str(getattr(worker, "_importing_artist", "") or "").strip():
        return True
    step = getattr(worker, "step", None)
    kind = str(getattr(step, "kind", "") or "")
    album = str(getattr(step, "album", "") or "").strip()
    if kind in _BUSY_STEPS and not album:
        return True
    return False


def current_album_folder_names(worker) -> set[str]:
    control = getattr(worker, "control", None)
    if control is not None and (control.is_paused() or control.is_stopped()):
        return set()
    step = getattr(worker, "step", None)
    kind = str(getattr(step, "kind", "") or "")
    if kind not in _BUSY_STEPS:
        return set()
    artist = str(getattr(step, "artist", "") or "")
    album = str(getattr(step, "album", "") or "").strip()
    if not album:
        return set()
    return {f"{safe_name(artist)} - {safe_name(album)}".casefold()}


def removal_lock_reason(worker, cfg) -> str:
    control = getattr(worker, "control", None)
    stopped = bool(control is not None and control.is_stopped())
    paused = bool(control is not None and control.is_paused())
    if not (stopped or paused):
        return "Stop or pause downloads first."
    step = getattr(worker, "step", None)
    kind = str(getattr(step, "kind", "") or "")
    # Pause and stop leave the current step in place. A leftover queued or
    # downloading step is not active work once downloads are paused or stopped.
    # An in-flight transfer is still refused below.
    if kind == "converting":
        return "Stop or pause downloads first."
    if getattr(worker, "active_transfers", None) or getattr(worker, "manual_transfers", None):
        return "A download is still active."
    thread = getattr(worker, "_import_thread", None)
    if thread is not None and thread.is_alive():
        return "Lidarr import is still running."
    if getattr(worker, "_import_armed", False) or getattr(worker, "_import_artists", None):
        return "A Lidarr import is queued."
    if str(getattr(worker, "_importing_artist", "") or "").strip():
        return "Lidarr import is still running."
    grabs, error = read_bridge_grabs(cfg)
    if grabs is None:
        return error or "Bridge database cannot be read"
    if unfinished_grabs(grabs):
        return "A bridge grab is still active."
    return ""


class _InstanceView:
    def __init__(self, spec: dict, client: LidarrClient) -> None:
        self.spec = spec
        self.client = client
        self.name = spec.get("name") or "Home"
        self.scan_path = str(spec.get("scan_path") or "")
        self.albums: list[dict] = []
        self.album_by_id: dict[int, dict] = {}
        self.album_by_mb: dict[str, list[dict]] = {}
        self.album_by_name: dict[tuple[str, str], list[dict]] = {}
        self.artists: list[dict] = []
        self.artist_by_name: dict[str, dict | None] = {}
        self.artist_by_id: dict[int, dict] = {}
        self.artist_paths: list[str] = []
        self.resolved_roots: list[str] = []
        self.mb_queried: set[str] = set()
        self.album_id_misses: set[int] = set()
        self.artist_albums_queried: set[int] = set()
        self.roots: list[str] = []
        self.tracks: dict[int, list[dict]] = {}
        self.files: dict[int, list[dict]] = {}
        self.manual: dict[str, list[dict] | None] = {}
        self.queue: list[dict] = []
        self.commands: list[dict] = []
        self.audio_folders: set[str] = set()

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass


def _album_artist(album: dict) -> str:
    artist = album.get("artist") if isinstance(album.get("artist"), dict) else {}
    return str(artist.get("artistName") or album.get("artistName") or "")


def command_moves_files(cmd: dict) -> bool:
    """True when a running Lidarr command is not a known read-only task.

    Unknown or new command names fail closed and protect Complete.
    """
    if not isinstance(cmd, dict):
        return False
    status = str(cmd.get("status") or "").casefold()
    if status not in _ACTIVE_COMMAND_STATUS:
        return False
    name = str(cmd.get("name") or cmd.get("commandName") or "").casefold().replace(" ", "")
    if not name:
        return True
    return name not in _SAFE_COMMANDS


def slim_artist(artist: dict) -> dict:
    return {
        "id": artist.get("id"),
        "foreignArtistId": artist.get("foreignArtistId") or "",
        "artistName": artist.get("artistName") or "",
        "sortName": artist.get("sortName") or "",
        "path": artist.get("path") or "",
        "rootFolderPath": artist.get("rootFolderPath") or "",
    }


def slim_album(album: dict, artists_by_id: dict[int, dict] | None = None) -> dict:
    artist = _album_artist(album)
    if not artist and artists_by_id:
        try:
            artist_id = int(album.get("artistId") or 0)
        except (TypeError, ValueError):
            artist_id = 0
        mapped = artists_by_id.get(artist_id) if artist_id else None
        if mapped:
            artist = str(mapped.get("artistName") or "")
    releases = []
    raw_releases = album.get("releases") if isinstance(album.get("releases"), list) else []
    for item in raw_releases:
        if isinstance(item, dict) and item.get("foreignReleaseId"):
            releases.append({"foreignReleaseId": str(item.get("foreignReleaseId") or "")})
    return {
        "id": album.get("id"),
        "title": album.get("title") or "",
        "foreignAlbumId": album.get("foreignAlbumId") or "",
        "foreignReleaseId": album.get("foreignReleaseId") or "",
        "artistName": artist,
        "artist": {"artistName": artist},
        "releases": releases,
        "path": album.get("path") or "",
        "artistId": album.get("artistId") or (album.get("artist") or {}).get("id") if isinstance(album.get("artist"), dict) else album.get("artistId"),
    }


def slim_track(track: dict) -> dict:
    nested = track.get("trackFile") if isinstance(track.get("trackFile"), dict) else None
    return {
        "id": track.get("id"),
        "albumId": track.get("albumId"),
        "title": track.get("title") or "",
        "hasFile": bool(track.get("hasFile")),
        "foreignRecordingId": track.get("foreignRecordingId") or "",
        "foreignTrackId": track.get("foreignTrackId") or "",
        "trackFileId": track.get("trackFileId") or (nested.get("id") if nested else None),
        "trackFile": {"id": nested.get("id")} if nested and nested.get("id") else None,
    }


def slim_track_file(track_file: dict) -> dict:
    quality = track_file.get("quality") if isinstance(track_file.get("quality"), dict) else {}
    inner = quality.get("quality") if isinstance(quality.get("quality"), dict) else quality
    media = track_file.get("mediaInfo") if isinstance(track_file.get("mediaInfo"), dict) else {}
    track_ids = track_file.get("trackIds") if isinstance(track_file.get("trackIds"), list) else []
    return {
        "id": track_file.get("id"),
        "path": track_file.get("path") or "",
        "quality": {"quality": {"name": str((inner or {}).get("name") or quality.get("name") or "")}},
        "mediaInfo": {"audioBitRate": media.get("audioBitRate") or ""},
        "trackId": track_file.get("trackId"),
        "trackIds": list(track_ids),
    }


def slim_manual(row: dict) -> dict:
    album = row.get("album") if isinstance(row.get("album"), dict) else None
    tracks = []
    raw_tracks = row.get("tracks") if isinstance(row.get("tracks"), list) else []
    for item in raw_tracks:
        if isinstance(item, dict) and item.get("id") is not None:
            tracks.append({"id": item.get("id"), "title": item.get("title") or ""})
    track = row.get("track") if isinstance(row.get("track"), dict) else None
    return {
        "path": row.get("path") or "",
        "relativePath": row.get("relativePath") or "",
        "albumId": row.get("albumId") or (album.get("id") if album else None),
        "album": {"id": album.get("id")} if album else None,
        "tracks": tracks,
        "track": {"id": track.get("id")} if track and track.get("id") is not None else None,
    }


def slim_queue(record: dict) -> dict:
    return {
        "outputPath": record.get("outputPath") or "",
        "downloadFolder": record.get("downloadFolder") or "",
        "path": record.get("path") or "",
        "folder": record.get("folder") or "",
    }


def slim_command(cmd: dict) -> dict:
    return {
        "name": cmd.get("name") or cmd.get("commandName") or "",
        "status": cmd.get("status") or "",
    }


def index_albums(view: "_InstanceView") -> None:
    view.album_by_id = {}
    view.album_by_mb = {}
    view.album_by_name = {}
    for album in view.albums:
        try:
            album_id = int(album.get("id"))
        except (TypeError, ValueError):
            continue
        view.album_by_id[album_id] = album
        keys = {
            str(album.get("foreignAlbumId") or "").casefold(),
            str(album.get("foreignReleaseId") or "").casefold(),
        }
        for item in album.get("releases") or []:
            if isinstance(item, dict):
                keys.add(str(item.get("foreignReleaseId") or "").casefold())
        for key in keys:
            if key:
                view.album_by_mb.setdefault(key, []).append(album)
        name_key = (_album_artist(album).casefold(), str(album.get("title") or "").casefold())
        if name_key[0] and name_key[1]:
            view.album_by_name.setdefault(name_key, []).append(album)


def _album_ids_from_tags(ids: TagIds) -> set[str]:
    return {item for item in (ids.release_ids | ids.group_ids) if item}


def _match_album(albums: list[dict], ids: TagIds, hint_artist: str, hint_album: str, view: "_InstanceView | None" = None) -> dict | None:
    wanted = _album_ids_from_tags(ids)
    hits: list[dict] = []
    seen: set[int] = set()
    if wanted:
        pool = []
        if view is not None and view.album_by_mb:
            for key in wanted:
                pool.extend(view.album_by_mb.get(key, []))
        else:
            pool = list(albums)
        for album in pool:
            try:
                album_id = int(album.get("id"))
            except (TypeError, ValueError):
                album_id = id(album)
            if album_id in seen:
                continue
            seen.add(album_id)
            group = str(album.get("foreignAlbumId") or "").casefold()
            release = str(album.get("foreignReleaseId") or "").casefold()
            releases = album.get("releases") if isinstance(album.get("releases"), list) else []
            release_ids = {str(item.get("foreignReleaseId") or "").casefold() for item in releases if isinstance(item, dict)}
            if group in wanted or release in wanted or (wanted & release_ids):
                hits.append(album)
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return None
    # Folder names are hints only: used to pick which album's tracks to load,
    # never as proof that a file belongs to that album.
    artist = (hint_artist or "").casefold()
    title = (hint_album or "").casefold()
    if artist and title:
        if view is not None and view.album_by_name:
            named = list(view.album_by_name.get((artist, title), []))
        else:
            named = [
                album
                for album in albums
                if _album_artist(album).casefold() == artist and str(album.get("title") or "").casefold() == title
            ]
        if len(named) == 1:
            return named[0]
    return None


def _folder_hint(folder: Path) -> tuple[str, str]:
    name = folder.name
    if " - " not in name:
        return "", name
    artist, album = name.split(" - ", 1)
    if album.endswith(")") and " (" in album:
        album = album[: album.rfind(" (")]
    return artist.strip(), album.strip()


def _track_by_recording(tracks: list[dict], recording_id: str) -> list[dict]:
    wanted = recording_id.casefold()
    return [track for track in tracks if str(track.get("foreignRecordingId") or "").casefold() == wanted]


def _track_by_foreign_track(tracks: list[dict], track_id: str, album_id: int | None) -> list[dict]:
    wanted = track_id.casefold()
    found = []
    for track in tracks:
        if str(track.get("foreignTrackId") or "").casefold() != wanted:
            continue
        if album_id is not None and int(track.get("albumId") or 0) not in {0, int(album_id)}:
            continue
        found.append(track)
    return found


def _manual_for_file(rows: list[dict], path: Path, mapped_paths: list[str]) -> dict | None:
    wanted_paths = {_fold_path(path)}
    wanted_folders: set[str] = set()
    folder_known = False
    for mapped in mapped_paths:
        wanted_paths.add(_fold_path(mapped))
        mapped_path = Path(str(mapped).replace("\\", "/"))
        if mapped_path.name.casefold() == path.name.casefold():
            wanted_folders.add(_fold_path(str(mapped_path.parent)))
        else:
            wanted_folders.add(_fold_path(mapped))
        folder_known = True
    hits = []
    for row in rows:
        raw = str(row.get("path") or row.get("relativePath") or "")
        if not raw:
            continue
        folded = _fold_path(raw)
        if folded in wanted_paths:
            hits.append(row)
            continue
        raw_parent = _fold_path(str(Path(raw.replace("\\", "/")).parent))
        raw_name = Path(raw.replace("\\", "/")).name.casefold()
        if folder_known:
            if raw_parent in wanted_folders and raw_name == path.name.casefold():
                hits.append(row)
            continue
        if raw_name == path.name.casefold():
            hits.append(row)
    if len(hits) == 1:
        return hits[0]
    return None


def _manual_track(row: dict | None) -> dict | None:
    if not isinstance(row, dict):
        return None
    tracks = row.get("tracks")
    if isinstance(tracks, list):
        chosen = [item for item in tracks if isinstance(item, dict)]
        if len(chosen) == 1:
            return chosen[0]
        return None
    track = row.get("track")
    return track if isinstance(track, dict) else None


def _track_file_for(track: dict, files: list[dict]) -> dict | None:
    nested = track.get("trackFile") if isinstance(track.get("trackFile"), dict) else None
    file_id = track.get("trackFileId")
    if not file_id and nested:
        file_id = nested.get("id")
    if nested and nested.get("id"):
        return nested
    try:
        wanted = int(file_id) if file_id else None
    except (TypeError, ValueError):
        wanted = None
    if wanted:
        for item in files:
            if int(item.get("id") or 0) == wanted:
                return item
    track_id = track.get("id")
    matches = [item for item in files if item.get("trackId") == track_id or track_id in (item.get("trackIds") or [])]
    if len(matches) == 1:
        return matches[0]
    return None


def _library_reachable_missing(library_path: str, complete_dir: Path) -> bool:
    """True when the library path looks local and the file is not on disk."""
    text = (library_path or "").strip()
    if not text:
        return True
    path = Path(text)
    try:
        if path.exists():
            return False
    except OSError:
        return True
    # A path we can form on this OS and whose parent exists is locally reachable.
    try:
        parent = path.parent
        if parent.exists():
            return True
    except OSError:
        return True
    if _is_relative_to(path, complete_dir):
        return True
    return False


class CleanupScanner:
    def __init__(
        self,
        cfg,
        worker,
        *,
        clients: dict[str, Any] | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.cfg = cfg
        self.worker = worker
        self._clients = clients
        self._now = now or time.time

    def scan(
        self,
        *,
        on_progress: Callable[[int, int, str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> ScanResult:
        started = self._now()
        root = Path(self.cfg.complete_dir)
        _REALPATH_DIR_CACHE.clear()
        result = ScanResult(started_at=started, root=root)
        result.delete_mode = "recycle" if recycle_bin_available(root) else "permanent"
        views: list[_InstanceView] = []
        try:
            views = self._open_instances()
            refuse = self._preflight(views, root, on_progress=on_progress, should_cancel=should_cancel)
            if refuse:
                result.error = refuse
                return result
            grabs, bridge_error = read_bridge_grabs(self.cfg)
            if grabs is None:
                result.error = bridge_error or "Bridge database cannot be read"
                return result
            blocking = self._global_block_message(views)
            if blocking:
                result.error = blocking
                result.items = []
                result.reclaimable = 0
                return result
            protect_all = worker_holds_scan_root(self.worker)
            protected = protected_folder_names(self.worker.store)
            protected |= current_album_folder_names(self.worker)
            protected |= self._queue_folder_names(views, root)
            protected |= self._bridge_folder_names(grabs, root)
            files = self._walk(root, on_progress=on_progress, should_cancel=should_cancel)
            total = max(1, len(files))
            by_album: dict[Path, list[Path]] = {}
            audio_by_album: dict[Path, list[Path]] = {}
            audio_folders: set[str] = set()
            for path in files:
                album = album_folder_for(path, root)
                by_album.setdefault(album, []).append(path)
                audio_by_album.setdefault(album, [])
                if path.suffix.lower() in AUDIO_EXT:
                    audio_by_album[album].append(path)
                    audio_folders.add(str(path.parent))
            for view in views:
                view.audio_folders = set(audio_folders)
            judged: dict[Path, CleanupItem] = {}
            last_progress = 0.0
            for index, path in enumerate(files, start=1):
                if should_cancel is not None and should_cancel():
                    result.cancelled = True
                    result.error = "Scan cancelled"
                    return result
                if index % _YIELD_EVERY == 0:
                    time.sleep(0)
                if on_progress is not None:
                    now = time.monotonic()
                    if index == total or (now - last_progress) >= _PROGRESS_INTERVAL:
                        on_progress(index, total, path.name)
                        last_progress = now
                if path.suffix.lower() not in AUDIO_EXT:
                    continue
                album = album_folder_for(path, root)
                if protect_all or folder_is_protected(album, protected):
                    judged[path] = CleanupItem(
                        path=path,
                        folder=path.parent,
                        group=self._group_for(path, root),
                        kind="audio",
                        candidate=False,
                        checked=False,
                        size=(file_stat(path).size if file_stat(path) else 0),
                        stat=file_stat(path),
                        reason="Active work",
                    )
                    continue
                judged[path] = self._judge_audio(
                    path,
                    root,
                    views,
                    protect_all=protect_all,
                    protected=protected,
                )
            items: list[CleanupItem] = []
            for album in sorted(by_album, key=lambda item: str(item).casefold()):
                audio_items = [judged[path] for path in audio_by_album.get(album, []) if path in judged]
                all_audio_matched = bool(audio_items) and all(item.candidate for item in audio_items)
                for item in audio_items:
                    items.append(item)
                for path in by_album.get(album, []):
                    if path.suffix.lower() in AUDIO_EXT:
                        continue
                    items.append(
                        self._judge_sidecar(
                            path,
                            root,
                            eligible=all_audio_matched
                            and not protect_all
                            and not folder_is_protected(album, protected),
                        )
                    )
            result.items = items
            result.reclaimable = sum(item.size for item in items if item.candidate)
            return result
        except LidarrUnreachable:
            result.error = "Lidarr unreachable"
            return result
        except CleanupCancelled:
            result.cancelled = True
            result.error = "Scan cancelled"
            return result
        except CleanupError as exc:
            result.error = str(exc)
            return result
        except Exception as exc:
            log.exception("Cleanup scan failed")
            result.error = str(exc) or "Cleanup scan failed"
            return result
        finally:
            result.finished_at = self._now()
            if self._clients is None:
                for view in views:
                    view.close()

    def _open_instances(self) -> list[_InstanceView]:
        views = []
        for spec in lidarr_instances_from(self.cfg):
            if self._clients is not None:
                client = self._clients.get(spec["name"]) or self._clients.get(spec["url"])
                if client is None:
                    raise CleanupError("Lidarr unreachable")
            else:
                client = LidarrClient(spec["url"], spec["api_key"])
            views.append(_InstanceView(spec, client))
        if not views:
            raise CleanupError("No Lidarr instance is configured")
        return views

    def _preflight(
        self,
        views: list[_InstanceView],
        root: Path,
        *,
        on_progress: Callable[[int, int, str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> str:
        if not root.is_dir():
            return "The complete folder is missing."
        try:
            resolved_scan = os.path.realpath(root)
        except OSError:
            resolved_scan = str(root)
        self._resolved_scan_root = resolved_scan
        for index, view in enumerate(views, start=1):
            if should_cancel is not None and should_cancel():
                raise CleanupCancelled()
            if on_progress is not None:
                on_progress(index, max(1, len(views)), f"Reading Lidarr {view.name}")
            try:
                view.client.ping()
            except Exception:
                return "Lidarr unreachable"
            if should_cancel is not None and should_cancel():
                raise CleanupCancelled()
            try:
                roots = view.client.root_folders()
            except Exception:
                return "Could not read Lidarr root folders."
            if not isinstance(roots, list) or not roots:
                return "Could not read Lidarr root folders."
            view.roots = [str(item.get("path") or "") for item in roots if isinstance(item, dict)]
            del roots
            if not any(view.roots):
                return "Could not read Lidarr root folders."
            view.resolved_roots = []
            for folder in view.roots:
                if should_cancel is not None and should_cancel():
                    raise CleanupCancelled()
                if not folder:
                    continue
                if _lexical_overlap(root, folder) or _lexical_overlap(resolved_scan, folder):
                    return "The complete folder overlaps a Lidarr root folder."
                try:
                    resolved_root = os.path.realpath(folder)
                except OSError:
                    resolved_root = folder
                view.resolved_roots.append(resolved_root)
                if _lexical_overlap(resolved_scan, resolved_root) or _overlap(Path(resolved_scan), Path(resolved_root)):
                    return "The complete folder overlaps a Lidarr root folder."
            if should_cancel is not None and should_cancel():
                raise CleanupCancelled()
            try:
                artists = view.client.artists()
            except Exception:
                return "Lidarr unreachable"
            slimmed = [slim_artist(item) for item in artists if isinstance(item, dict)]
            del artists
            view.artists = slimmed
            view.artist_by_name = {}
            view.artist_by_id = {}
            view.artist_paths = []
            for artist in view.artists:
                if should_cancel is not None and should_cancel():
                    raise CleanupCancelled()
                try:
                    artist_id = int(artist.get("id"))
                except (TypeError, ValueError):
                    artist_id = 0
                if artist_id:
                    view.artist_by_id[artist_id] = artist
                name = str(artist.get("artistName") or "").casefold()
                if name:
                    if name in view.artist_by_name:
                        view.artist_by_name[name] = None
                    else:
                        view.artist_by_name[name] = artist
                path = str(artist.get("path") or "")
                if not path:
                    continue
                view.artist_paths.append(path)
                if _lexical_overlap(path, root) or _lexical_overlap(path, resolved_scan):
                    try:
                        resolved_artist = os.path.realpath(path)
                    except OSError:
                        resolved_artist = path
                    if _lexical_overlap(resolved_artist, resolved_scan) or _overlap(Path(resolved_scan), Path(resolved_artist)):
                        return "The complete folder overlaps a Lidarr root folder."
                    continue
                inside_known_root = any(
                    _lexical_inside(path, known) for known in view.roots + view.resolved_roots
                )
                if inside_known_root:
                    continue
                try:
                    resolved_artist = os.path.realpath(path)
                except OSError:
                    resolved_artist = path
                if _lexical_overlap(resolved_artist, resolved_scan) or _overlap(Path(resolved_scan), Path(resolved_artist)):
                    return "The complete folder overlaps a Lidarr root folder."
            view.albums = []
            view.album_by_id = {}
            view.album_by_mb = {}
            view.album_by_name = {}
            view.mb_queried = set()
            view.album_id_misses = set()
            view.artist_albums_queried = set()
            try:
                queue = view.client.queue_records()
                commands = view.client.commands()
            except Exception:
                return "Lidarr unreachable"
            view.queue = [slim_queue(item) for item in queue if isinstance(item, dict)]
            view.commands = [slim_command(item) for item in commands if isinstance(item, dict)]
            del queue
            del commands
            time.sleep(0)
        return ""

    def _guard_roots(self, view: _InstanceView) -> list[str]:
        return list(view.roots) + list(view.artist_paths)

    def _cache_album(self, view: _InstanceView, album: dict) -> dict:
        view.albums.append(album)
        index_albums(view)
        return album

    def _albums_for_foreign_id(self, view: _InstanceView, foreign_id: str) -> list[dict]:
        key = (foreign_id or "").casefold()
        if not key:
            return []
        if key not in view.mb_queried:
            view.mb_queried.add(key)
            payload = view.client.albums_by_foreign_id(foreign_id)
            rows = payload if isinstance(payload, list) else []
            del payload
            for item in rows:
                if isinstance(item, dict):
                    slim = slim_album(item, view.artist_by_id)
                    if slim.get("id") not in view.album_by_id:
                        self._cache_album(view, slim)
            del rows
        return list(view.album_by_mb.get(key, []))

    def _album_for_id(self, view: _InstanceView, album_id: int) -> dict | None:
        if album_id in view.album_by_id:
            return view.album_by_id[album_id]
        if album_id in view.album_id_misses:
            return None
        payload = view.client.album_by_id(album_id)
        if not isinstance(payload, dict) or not payload.get("id"):
            view.album_id_misses.add(album_id)
            return None
        slim = slim_album(payload, view.artist_by_id)
        del payload
        return self._cache_album(view, slim)

    def _albums_for_artist_name(self, view: _InstanceView, artist_name: str) -> list[dict]:
        artist = view.artist_by_name.get((artist_name or "").casefold())
        if not artist:
            return []
        try:
            artist_id = int(artist.get("id"))
        except (TypeError, ValueError):
            return []
        if artist_id not in view.artist_albums_queried:
            view.artist_albums_queried.add(artist_id)
            payload = view.client.albums_for_artist(artist_id)
            rows = payload if isinstance(payload, list) else []
            del payload
            for item in rows:
                if isinstance(item, dict):
                    slim = slim_album(item, view.artist_by_id)
                    if slim.get("id") not in view.album_by_id:
                        self._cache_album(view, slim)
            del rows
        return [
            album
            for album in view.albums
            if int(album.get("artistId") or 0) == artist_id
        ]

    def _active_file_commands(self, views: list[_InstanceView]) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        for view in views:
            for cmd in view.commands:
                if not command_moves_files(cmd):
                    continue
                label = str(cmd.get("name") or cmd.get("commandName") or "Lidarr command").strip()
                key = label.casefold()
                if key in seen:
                    continue
                seen.add(key)
                names.append(label)
        return names

    def _global_block_message(self, views: list[_InstanceView]) -> str:
        commands = self._active_file_commands(views)
        if commands:
            joined = ", ".join(commands)
            return f"Lidarr is currently running {joined}. Wait for Lidarr to finish, then scan again."
        if worker_holds_scan_root(self.worker):
            return "Rummagarr is importing or downloading. Wait for that work to finish, then scan again."
        return ""

    def _queue_folder_names(self, views: list[_InstanceView], root: Path) -> set[str]:
        names: set[str] = set()
        remote = str(getattr(self.cfg, "bridge_remote_path", "") or "")
        for view in views:
            running = any(command_moves_files(cmd) for cmd in view.commands)
            if running:
                try:
                    for child in root.iterdir():
                        if child.is_dir():
                            names.add(child.name.casefold())
                            if child.name.casefold() == "review":
                                for nested in child.iterdir():
                                    if nested.is_dir():
                                        names.add(nested.name.casefold())
                except OSError:
                    pass
            for record in view.queue:
                for key in ("outputPath", "downloadFolder", "path", "folder"):
                    mapped = reverse_map(str(record.get(key) or ""), root, view.scan_path) or reverse_map(
                        str(record.get(key) or ""), root, remote
                    )
                    if mapped is None:
                        continue
                    folder = mapped if mapped.suffix == "" else mapped.parent
                    names.add(album_folder_for(folder, root).name.casefold())
        return names

    def _bridge_folder_names(self, grabs: list[dict], root: Path) -> set[str]:
        names: set[str] = set()
        remote = str(getattr(self.cfg, "bridge_remote_path", "") or "")
        for grab in unfinished_grabs(grabs):
            mapped = reverse_map(str(grab.get("content_path") or ""), root, remote)
            if mapped is None:
                mapped = reverse_map(str(grab.get("save_path") or ""), root, remote)
            if mapped is None:
                continue
            folder = mapped if mapped.suffix == "" else mapped.parent
            names.add(album_folder_for(folder, root).name.casefold())
        return names

    def _entry_is_reparse(self, entry: os.DirEntry) -> bool:
        try:
            if entry.is_symlink():
                return True
        except OSError:
            return True
        if os.name == "nt":
            try:
                info = entry.stat(follow_symlinks=False)
                attrs = getattr(info, "st_file_attributes", 0)
                if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                    return True
            except OSError:
                return True
        return False

    def _walk(
        self,
        root: Path,
        *,
        on_progress: Callable[[int, int, str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> list[Path]:
        found: list[Path] = []
        stack = [str(root)]
        folders = 0
        files_seen = 0
        last_progress = 0.0
        while stack:
            if should_cancel is not None and should_cancel():
                raise CleanupCancelled()
            current = stack.pop()
            folders += 1
            try:
                iterator = os.scandir(current)
            except OSError:
                continue
            with iterator:
                seen = 0
                for entry in iterator:
                    seen += 1
                    if seen % 50 == 0:
                        if should_cancel is not None and should_cancel():
                            raise CleanupCancelled()
                        time.sleep(0)
                    if self._entry_is_reparse(entry):
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                        is_file = entry.is_file(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir:
                        stack.append(entry.path)
                        continue
                    if not is_file:
                        continue
                    files_seen += 1
                    suffix = Path(entry.name).suffix.lower()
                    if suffix in AUDIO_EXT or suffix in SIDECAR_EXT:
                        found.append(Path(entry.path))
            now = time.monotonic()
            if on_progress is not None and (now - last_progress) >= _PROGRESS_INTERVAL:
                on_progress(
                    folders,
                    0,
                    f"Scanning folders... ({folders} folders, {files_seen} files)",
                )
                last_progress = now
            time.sleep(0)
        if on_progress is not None:
            on_progress(
                folders,
                0,
                f"Scanning folders... ({folders} folders, {files_seen} files)",
            )
        found.sort(key=lambda item: str(item).casefold())
        return found

    def _group_for(self, path: Path, root: Path) -> str:
        try:
            rel = Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(root)))
        except (ValueError, OSError):
            rel = Path(path.name)
        if rel.parts and rel.parts[0].casefold() == "review":
            return "review"
        return "leftover"

    def _mapped_folders(self, folder: Path, view: _InstanceView) -> list[str]:
        complete = Path(self.cfg.complete_dir)
        mapped = []
        scan = map_under(folder, complete, view.scan_path)
        mapped.append(scan)
        remote = str(getattr(self.cfg, "bridge_remote_path", "") or "")
        if remote:
            mapped.append(map_under(folder, complete, remote))
        mapped.append(str(folder))
        # unique, preserve order
        seen = set()
        out = []
        for item in mapped:
            key = item.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(item)
        return out

    def _folder_has_audio(self, folder: Path) -> bool:
        try:
            for child in folder.iterdir():
                if child.is_file() and not child.is_symlink() and child.suffix.lower() in AUDIO_EXT:
                    return True
        except OSError:
            return False
        return False

    def _manualimport(self, view: _InstanceView, folder: Path) -> list[dict] | None:
        key = str(folder)
        if key in view.manual:
            return view.manual[key]
        if view.audio_folders and key not in view.audio_folders:
            view.manual[key] = []
            return []
        if not self._folder_has_audio(folder):
            view.manual[key] = []
            return []
        last_error = False
        for mapped in self._mapped_folders(folder, view):
            try:
                rows = view.client.manual_import(mapped)
            except Exception:
                last_error = True
                continue
            if isinstance(rows, list) and rows:
                slim = [slim_manual(item) for item in rows if isinstance(item, dict)]
                view.manual[key] = slim
                return slim
            if isinstance(rows, list) and not rows:
                view.manual[key] = []
                # try next mapping
                continue
        if last_error and key not in view.manual:
            view.manual[key] = None
            return None
        view.manual.setdefault(key, [])
        return view.manual[key]

    def _instance_sees_folder(self, view: _InstanceView, folder: Path) -> bool | None:
        """True/False when sure. None when uncertain (fail closed: treat as seeing)."""
        complete = Path(self.cfg.complete_dir)
        scan = (view.scan_path or "").strip()
        if not scan:
            return None
        mapped_root = map_under(complete, complete, scan)
        if _paths_equal(scan, complete) or _fold_path(scan) == _fold_path(mapped_root) or _fold_path(scan) == _fold_path(complete):
            return True
        # scan_path is Lidarr's view of this complete folder
        if _overlap(Path(scan), complete):
            return True
        local_scan = Path(scan)
        try:
            if local_scan.exists() and local_scan.resolve() != complete.resolve():
                return False
        except OSError:
            return None
        return True

    def _load_album(self, view: _InstanceView, album_id: int) -> tuple[list[dict], list[dict]] | None:
        if album_id not in view.tracks:
            try:
                raw_tracks = view.client.tracks_for_album(album_id)
                view.tracks[album_id] = [slim_track(item) for item in raw_tracks if isinstance(item, dict)]
                del raw_tracks
            except Exception:
                return None
        if album_id not in view.files:
            try:
                raw_files = view.client.track_files_for_album(album_id)
                view.files[album_id] = [slim_track_file(item) for item in raw_files if isinstance(item, dict)]
                del raw_files
            except Exception:
                return None
        return view.tracks[album_id], view.files[album_id]

    def _judge_audio(
        self,
        path: Path,
        root: Path,
        views: list[_InstanceView],
        *,
        protect_all: bool,
        protected: set[str],
    ) -> CleanupItem:
        group = self._group_for(path, root)
        stat = file_stat(path)
        item = CleanupItem(
            path=path,
            folder=path.parent,
            group=group,
            kind="audio",
            candidate=False,
            checked=False,
            size=stat.size if stat else 0,
            stat=stat,
            reason="Kept",
        )
        album_dir = album_folder_for(path, root)
        if protect_all or folder_is_protected(album_dir, protected):
            item.reason = "Active work"
            return item
        if recently_written(path, now=self._now()):
            item.reason = "Written recently"
            return item
        if not contained_in_root(root, path) and not _is_relative_to(path, root):
            item.reason = "Outside the complete folder"
            return item
        tags = read_tag_ids(path)
        if tags.disagree:
            item.reason = "MusicBrainz ids disagree"
            return item
        votes = []
        seeing = 0
        for view in views:
            sees = self._instance_sees_folder(view, path.parent)
            if sees is False:
                continue
            seeing += 1
            verdict = self._instance_verdict(view, path, tags)
            if verdict is None:
                item.reason = "Lidarr did not confirm this file"
                return item
            votes.append(verdict)
        if seeing == 0 or not votes:
            item.reason = "No Lidarr instance confirmed this file"
            return item
        extra_roots = []
        for view in views:
            extra_roots.extend(self._guard_roots(view))
        if any(library_inside_scan_root(str(vote.get("library_path") or ""), self.cfg, extra_roots) for vote in votes):
            item.reason = "Library file is inside the complete folder"
            first = votes[0]
            item.artist = first.get("artist") or ""
            item.album = first.get("album") or ""
            item.quality = first.get("quality") or ""
            return item
        if not all(vote["ok"] for vote in votes):
            item.reason = votes[0].get("reason") or "Kept"
            first = votes[0]
            item.artist = first.get("artist") or ""
            item.album = first.get("album") or ""
            item.quality = first.get("quality") or ""
            return item
        artists = {vote.get("artist") or "" for vote in votes}
        albums = {vote.get("album") or "" for vote in votes}
        item.candidate = True
        item.checked = group != "review"
        item.artist = next(iter(artists)) if len(artists) == 1 else " / ".join(sorted(artists))
        item.album = next(iter(albums)) if len(albums) == 1 else " / ".join(sorted(albums))
        item.reason = votes[0].get("reason") or "Imported"
        item.quality = votes[0].get("quality") or ""
        item.album_ids = {vote["instance"]: vote["album_id"] for vote in votes}
        item.library_paths = {vote["instance"]: vote["library_path"] for vote in votes}
        item.track_ids = {vote["instance"]: vote["track_id"] for vote in votes}
        return item

    def _instance_verdict(self, view: _InstanceView, path: Path, tags: TagIds) -> dict | None:
        hint_artist, hint_album = _folder_hint(album_folder_for(path, Path(self.cfg.complete_dir)))
        for foreign_id in _album_ids_from_tags(tags):
            try:
                self._albums_for_foreign_id(view, foreign_id)
            except Exception:
                return None
        album = _match_album(view.albums, tags, hint_artist, hint_album, view)
        manual_rows = self._manualimport(view, path.parent)
        if manual_rows is None:
            return None
        mapped = self._mapped_folders(path.parent, view)
        mapped_files = [str(Path(folder) / path.name) if not folder.endswith(path.name) else folder for folder in mapped]
        mapped_files.extend(mapped)
        manual_row = _manual_for_file(manual_rows, path, mapped_files) if manual_rows else None
        manual_track = _manual_track(manual_row)
        if album is None and isinstance(manual_row, dict):
            album_id = manual_row.get("albumId") or (manual_row.get("album") or {}).get("id") if isinstance(manual_row.get("album"), dict) else manual_row.get("albumId")
            try:
                album_id = int(album_id) if album_id else None
            except (TypeError, ValueError):
                album_id = None
            if album_id:
                try:
                    album = self._album_for_id(view, album_id)
                except Exception:
                    return None
        if album is None and hint_artist and hint_album:
            try:
                self._albums_for_artist_name(view, hint_artist)
            except Exception:
                return None
            album = _match_album(view.albums, tags, hint_artist, hint_album, view)
        if album is None:
            return {"ok": False, "reason": "No matching album", "instance": view.name}
        try:
            album_id = int(album.get("id"))
        except (TypeError, ValueError):
            return None
        loaded = self._load_album(view, album_id)
        if loaded is None:
            return None
        tracks, files = loaded
        tag_track = None
        recording = next(iter(tags.recording_ids), "")
        release_track = next(iter(tags.track_ids), "")
        if recording:
            hits = _track_by_recording(tracks, recording)
            if len(hits) == 1:
                tag_track = hits[0]
            elif len(hits) > 1:
                return {"ok": False, "reason": "Ambiguous MusicBrainz match", "instance": view.name}
        if tag_track is None and (release_track or recording):
            fallback = release_track or recording
            hits = _track_by_foreign_track(tracks, fallback, album_id)
            if recording and not hits:
                hits = _track_by_foreign_track(tracks, recording, album_id)
            if len(hits) == 1:
                tag_track = hits[0]
            elif len(hits) > 1:
                return {"ok": False, "reason": "Ambiguous MusicBrainz match", "instance": view.name}
        chosen = None
        reason = ""
        if tag_track is not None and manual_track is not None:
            tag_id = int(tag_track.get("id") or 0)
            man_id = int(manual_track.get("id") or 0)
            if tag_id and man_id and tag_id != man_id:
                return {"ok": False, "reason": "Tags and Lidarr import disagree", "instance": view.name}
            chosen = tag_track
            reason = "MusicBrainz tags and Lidarr import"
        elif tag_track is not None:
            chosen = tag_track
            reason = "MusicBrainz tags"
        elif manual_track is not None:
            chosen = next((track for track in tracks if int(track.get("id") or 0) == int(manual_track.get("id") or 0)), manual_track)
            reason = "Lidarr manual import"
        else:
            return {"ok": False, "reason": "Unmatched track", "instance": view.name}
        if not chosen.get("hasFile"):
            return {"ok": False, "reason": "Lidarr track has no file", "instance": view.name, "artist": _album_artist(album), "album": album.get("title") or ""}
        track_file = _track_file_for(chosen, files)
        if not isinstance(track_file, dict) or not track_file.get("id"):
            return {"ok": False, "reason": "Lidarr track file is missing", "instance": view.name}
        library_path = str(track_file.get("path") or "")
        if not library_path:
            return {"ok": False, "reason": "Lidarr track file is missing", "instance": view.name}
        if _paths_equal(library_path, path):
            return {"ok": False, "reason": "Library file is this leftover", "instance": view.name, "library_path": library_path, "artist": _album_artist(album), "album": album.get("title") or ""}
        if library_inside_scan_root(library_path, self.cfg, self._guard_roots(view)):
            return {
                "ok": False,
                "reason": "Library file is inside the complete folder",
                "instance": view.name,
                "library_path": library_path,
                "artist": _album_artist(album),
                "album": str(album.get("title") or ""),
            }
        if _library_reachable_missing(library_path, Path(self.cfg.complete_dir)):
            # If the path exists, reachable_missing is False. If parent exists and file does not, keep.
            try:
                lib = Path(library_path)
                if lib.parent.exists() and not lib.exists():
                    return {"ok": False, "reason": "Library file is missing", "instance": view.name}
            except OSError:
                return {"ok": False, "reason": "Library file is missing", "instance": view.name}
        keep, quality = quality_keeps_leftover(path, track_file)
        artist = _album_artist(album)
        title = str(album.get("title") or "")
        if keep:
            left_rank, _ = leftover_quality_rank(path)
            lib_rank, _ = library_quality_rank(track_file)
            why = "Higher quality leftover" if left_rank and lib_rank and left_rank > lib_rank else "Quality could not be compared"
            return {
                "ok": False,
                "reason": why,
                "instance": view.name,
                "artist": artist,
                "album": title,
                "quality": quality,
            }
        return {
            "ok": True,
            "reason": reason,
            "instance": view.name,
            "artist": artist,
            "album": title,
            "quality": quality,
            "album_id": album_id,
            "library_path": library_path,
            "track_id": int(chosen.get("id") or 0),
        }

    def _sidecar_still_eligible(self, item: CleanupItem, root: Path, views, protect_all: bool, protected: set[str]) -> bool:
        album = album_folder_for(item.path, root)
        if protect_all or folder_is_protected(album, protected):
            return False
        audio_paths = [
            path
            for path in self._walk(root)
            if album_folder_for(path, root) == album and path.suffix.lower() in AUDIO_EXT
        ]
        if not audio_paths:
            return False
        for path in audio_paths:
            judged = self._judge_audio(path, root, views, protect_all=protect_all, protected=protected)
            if not judged.candidate:
                return False
        return True

    def _judge_sidecar(self, path: Path, root: Path, *, eligible: bool) -> CleanupItem:
        stat = file_stat(path)
        group = self._group_for(path, root)
        recent = recently_written(path, now=self._now())
        candidate = bool(eligible) and not recent
        return CleanupItem(
            path=path,
            folder=path.parent,
            group=group,
            kind="sidecar",
            candidate=candidate,
            checked=False,
            reason="Sidecar" if candidate else ("Written recently" if recent else "Sidecar kept"),
            size=stat.size if stat else 0,
            stat=stat,
        )


def prune_empty_folders(root: Path) -> int:
    """Remove empty subfolders inside complete_dir. Leaves complete_dir and Review."""
    root = Path(root)
    removed = 0
    if not root.is_dir():
        return 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        current = Path(dirpath)
        if current == root:
            continue
        if current.name.casefold() == "review" and current.parent == root:
            continue
        if not contained_in_root(root, current) and current.parent != root:
            if not _is_relative_to(current, root):
                continue
        try:
            if current.is_symlink():
                continue
            next(current.iterdir())
        except StopIteration:
            try:
                current.rmdir()
                removed += 1
            except OSError:
                pass
        except OSError:
            pass
    return removed


def _stat_changed(path: Path, previous: FileStat | None) -> bool:
    current = file_stat(path)
    if current is None or previous is None:
        return True
    return current.size != previous.size or current.mtime != previous.mtime or current.ctime != previous.ctime


def current_delete_mode(root: Path) -> str:
    return "recycle" if recycle_bin_available(root) else "permanent"


def permanent_unlink(path: Path, root: Path) -> None:
    """Delete one leftover. Does not chmod a read-only file to force removal."""
    path = Path(path)
    root = Path(root)
    if path.is_symlink() or not contained_in_root(root, path):
        raise OSError("Outside the complete folder")
    if not path.is_file():
        raise OSError("Not a regular file")
    os.unlink(path)


def remove_selected(
    cfg,
    worker,
    scan: ScanResult,
    selected: list[Path],
    *,
    clients: dict[str, Any] | None = None,
    recycler: Callable[[Path, Path], None] | None = None,
    now: Callable[[], float] | None = None,
    delete_mode: str = "recycle",
) -> RemovalResult:
    clock = now or time.time
    _REALPATH_DIR_CACHE.clear()
    result = RemovalResult()
    mode = (delete_mode or "recycle").strip().casefold() or "recycle"
    result.delete_mode = mode
    if mode not in {"recycle", "permanent"}:
        result.error = "Unknown delete mode."
        return result
    if scan.expired(clock()):
        result.error = "Scan results expired. Scan again before removing files."
        return result
    lock = removal_lock_reason(worker, cfg)
    if lock:
        result.error = lock
        return result
    root = Path(cfg.complete_dir)
    available = current_delete_mode(root)
    scanned = (getattr(scan, "delete_mode", "") or "recycle").strip().casefold() or "recycle"
    if scanned != available:
        result.error = "Recycle Bin availability changed. Scan again before removing files."
        return result
    if available == "recycle" and mode == "permanent":
        result.error = "Recycle Bin is available. Permanent delete is refused."
        return result
    if available == "permanent" and mode != "permanent":
        result.error = "Recycle Bin is not available. Confirm permanent delete."
        return result
    wanted = {Path(path) for path in selected}
    items = [item for item in scan.items if item.path in wanted and item.candidate]
    if not items:
        result.error = "No selected files can be removed."
        return result
    if mode == "recycle":
        try:
            recycle_precheck(root, [item.path for item in items])
        except RecycleError:
            result.error = RECYCLE_UNAVAILABLE
            return result
        send = recycler or recycle_file
    else:
        send = recycler or permanent_unlink
    scanner = CleanupScanner(cfg, worker, clients=clients, now=clock)
    views: list[_InstanceView] = []
    cache_started = clock()
    try:
        views = scanner._open_instances()
        refuse = scanner._preflight(views, root)
        if refuse:
            result.error = refuse
            result.stopped = True
            return result
        grabs, bridge_error = read_bridge_grabs(cfg)
        if grabs is None:
            result.error = bridge_error or "Bridge database cannot be read"
            result.stopped = True
            return result
        for item in items:
            if clock() - cache_started > REMOVAL_CACHE_SECONDS:
                for view in views:
                    view.tracks.clear()
                    view.files.clear()
                    view.manual.clear()
                    view.queue = []
                    view.commands = []
                refuse = scanner._preflight(views, root)
                if refuse:
                    result.error = refuse
                    result.stopped = True
                    break
                cache_started = clock()
            lock = removal_lock_reason(worker, cfg)
            if lock:
                result.error = lock
                result.stopped = True
                break
            if current_delete_mode(root) != available:
                result.error = "Recycle Bin availability changed. Scan again before removing files."
                result.stopped = True
                break
            if not item.path.exists():
                result.skipped.append((item.path, "File is gone"))
                continue
            if _stat_changed(item.path, item.stat):
                result.skipped.append((item.path, "File changed since the scan"))
                continue
            if recently_written(item.path, now=clock()):
                result.skipped.append((item.path, "Written recently"))
                continue
            if not contained_in_root(root, item.path):
                result.skipped.append((item.path, "Outside the complete folder"))
                continue
            protect_all = worker_holds_scan_root(worker)
            protected = protected_folder_names(worker.store)
            protected |= current_album_folder_names(worker)
            protected |= scanner._queue_folder_names(views, root)
            protected |= scanner._bridge_folder_names(grabs, root)
            album_dir = album_folder_for(item.path, root)
            if protect_all or folder_is_protected(album_dir, protected):
                result.skipped.append((item.path, "Active work"))
                continue
            if item.kind == "sidecar":
                if not scanner._sidecar_still_eligible(item, root, views, protect_all, protected):
                    result.skipped.append((item.path, "Sidecar kept"))
                    continue
            if item.kind == "audio":
                tags = read_tag_ids(item.path)
                changed = False
                for view in views:
                    sees = scanner._instance_sees_folder(view, item.folder)
                    if sees is False:
                        continue
                    album_id = item.album_ids.get(view.name)
                    if album_id:
                        view.tracks.pop(album_id, None)
                        view.files.pop(album_id, None)
                    view.manual.pop(str(item.folder), None)
                    verdict = scanner._instance_verdict(view, item.path, tags)
                    if verdict is None:
                        result.error = "Lidarr unreachable"
                        result.stopped = True
                        changed = True
                        break
                    if not verdict.get("ok"):
                        result.skipped.append((item.path, "Lidarr evidence changed"))
                        changed = True
                        break
                    library = str(verdict.get("library_path") or "")
                    previous = item.library_paths.get(view.name) or ""
                    if previous and library and not _paths_equal(previous, library):
                        result.skipped.append((item.path, "Lidarr evidence changed"))
                        changed = True
                        break
                    extra_roots = []
                    for view in views:
                        extra_roots.extend(scanner._guard_roots(view))
                    if library_inside_scan_root(library, cfg, extra_roots):
                        result.skipped.append((item.path, "Library file is inside the complete folder"))
                        changed = True
                        break
                    if library:
                        lib = Path(library)
                        try:
                            if lib.parent.exists() and not lib.exists():
                                result.skipped.append((item.path, "Library file is missing"))
                                changed = True
                                break
                        except OSError:
                            result.skipped.append((item.path, "Library file is missing"))
                            changed = True
                            break
                if result.stopped:
                    break
                if changed:
                    continue
            if item.path.is_symlink() or not contained_in_root(root, item.path):
                result.skipped.append((item.path, "Outside the complete folder"))
                continue
            if _stat_changed(item.path, item.stat):
                result.skipped.append((item.path, "File changed since the scan"))
                continue
            try:
                send(item.path, root)
            except RecycleError as exc:
                result.error = str(exc) or RECYCLE_UNAVAILABLE
                result.stopped = True
                break
            except OSError as exc:
                log.exception("Could not remove %s", item.path)
                result.skipped.append((item.path, str(exc) or "Could not delete"))
                result.error = str(exc) or "Could not delete"
                result.stopped = True
                break
            except Exception:
                log.exception("Could not remove %s", item.path)
                result.error = RECYCLE_UNAVAILABLE if mode == "recycle" else "Could not delete"
                result.stopped = True
                break
            if mode == "permanent":
                log.info("Permanently deleted %s", item.path)
            else:
                log.info("Moved %s to the Recycle Bin", item.path)
            result.recycled.append(item.path)
        if not result.stopped and not result.error:
            prune_empty_folders(root)
        return result
    except LidarrUnreachable:
        result.error = "Lidarr unreachable"
        result.stopped = True
        return result
    finally:
        if clients is None:
            for view in views:
                view.close()

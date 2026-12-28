"""Cleanup matching, staging guards, and pre-delete evidence checks."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import struct
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from activity import Step
from cleanup import (
    CleanupScanner,
    format_size,
    prune_empty_folders,
    read_tag_ids,
    recently_written,
    remove_selected,
    reverse_map,
)
from tests.conftest import make_worker
from worker import safe_name

REC_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
REC_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
REL = "cccccccc-cccc-cccc-cccc-cccccccccccc"
GROUP = "dddddddd-dddd-dddd-dddd-dddddddddddd"
TRACK_FOREIGN = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"

_M4A = base64.b64decode(
    "AAAAHGZ0eXBNNEEgAAACAE00QSBpc29taXNvMgAAAAhmcmVlAAAAKW1kYXTeAgBMYXZjNjAuMzEuMTAyAAIwQA4BGCAHARggBwEYIAcAAAMLbW9vdgAAAGxtdmhkAAAAAAAAAAAAAAAAAAAD6AAAADIAAQAAAQAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAAAjV0cmFrAAAAXHRraGQAAAADAAAAAAAAAAAAAAABAAAAAAAAADIAAAAAAAAAAAAAAAEBAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAkZWR0cwAAABxlbHN0AAAAAAAAAAEAAAAyAAAEAAABAAAAAAGtbWRpYQAAACBtZGhkAAAAAAAAAAAAAAAAAACsRAAADJ1VxAAAAAAALWhkbHIAAAAAAAAAAHNvdW4AAAAAAAAAAAAAAABTb3VuZEhhbmRsZXIAAAABWG1pbmYAAAAQc21oZAAAAAAAAAAAAAAAJGRpbmYAAAAcZHJlZgAAAAAAAAABAAAADHVybCAAAAABAAABHHN0YmwAAABqc3RzZAAAAAAAAAABAAAAWm1wNGEAAAAAAAAAAQAAAAAAAAAAAAEAEAAAAACsRAAAAAAANmVzZHMAAAAAA4CAgCUAAQAEgICAF0AVAAAAAAD6AAAADhUFgICABRIIVuUABoCAgAECAAAAIHN0dHMAAAAAAAAAAgAAAAMAAAQAAAAAAQAAAJ0AAAAcc3RzYwAAAAAAAAABAAAAAQAAAAQAAAABAAAAJHN0c3oAAAAAAAAAAAAAAAQAAAAVAAAABAAAAAQAAAAEAAAAFHN0Y28AAAAAAAAAAQAAACwAAAAac2dwZAEAAAByb2xsAAAAAgAAAAH//wAAABxzYmdwAAAAAHJvbGwAAAABAAAABAAAAAEAAABidWR0YQAAAFptZXRhAAAAAAAAACFoZGxyAAAAAAAAAABtZGlyYXBwbAAAAAAAAAAAAAAAAC1pbHN0AAAAJal0b28AAAAdZGF0YQAAAAEAAAAATGF2ZjYwLjE2LjEwMA=="
)


def _flac_bytes() -> bytes:
    packed = (44100 << 44) | (0 << 41) | (15 << 36) | 0
    streaminfo = struct.pack(">HH", 4096, 4096)
    streaminfo += (0).to_bytes(3, "big") + (0).to_bytes(3, "big")
    streaminfo += packed.to_bytes(8, "big")
    streaminfo += b"\x00" * 16
    return b"fLaC" + bytes([0x80, 0x00, 0x00, 34]) + streaminfo


def write_flac(path: Path, *, recording: str = "", release: str = REL, group: str = GROUP, extra_recording: str = "") -> Path:
    from mutagen.flac import FLAC

    path.write_bytes(_flac_bytes())
    audio = FLAC(path)
    if recording:
        audio["MUSICBRAINZ_TRACKID"] = recording
    if extra_recording:
        audio["MUSICBRAINZ_TRACKID"] = [recording, extra_recording] if recording else extra_recording
    if release:
        audio["MUSICBRAINZ_ALBUMID"] = release
    if group:
        audio["MUSICBRAINZ_RELEASEGROUPID"] = group
    audio.save()
    return path


def write_mp3(path: Path, *, recording: str = "", ufid: str = "", release: str = REL, group: str = GROUP) -> Path:
    from mutagen.id3 import ID3, TXXX, UFID
    from mutagen.mp3 import MP3

    frame = bytes([0xFF, 0xFB, 0x90, 0x00]) + b"\x00" * 413
    path.write_bytes(frame * 8)
    audio = MP3(path)
    audio.add_tags()
    tags = audio.tags
    if recording:
        tags.add(TXXX(encoding=3, desc="MusicBrainz Track Id", text=[recording]))
    if release:
        tags.add(TXXX(encoding=3, desc="MusicBrainz Album Id", text=[release]))
    if group:
        tags.add(TXXX(encoding=3, desc="MusicBrainz Release Group Id", text=[group]))
    if ufid:
        tags.add(UFID(owner="http://musicbrainz.org", data=ufid.encode("ascii")))
    tags.save(path)
    return path


def write_m4a(path: Path, *, recording: str = "", release: str = REL, group: str = GROUP) -> Path:
    from mutagen.mp4 import MP4

    path.write_bytes(_M4A)
    audio = MP4(path)
    free = "----:com.apple.iTunes:"
    if recording:
        audio[free + "MusicBrainz Track Id"] = [recording.encode("utf-8")]
    if release:
        audio[free + "MusicBrainz Album Id"] = [release.encode("utf-8")]
    if group:
        audio[free + "MusicBrainz Release Group Id"] = [group.encode("utf-8")]
    audio.save()
    return path


def aged(path: Path, *, seconds: float = 3600) -> Path:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))
    return path


class FakeLidarr:
    def __init__(
        self,
        *,
        albums=None,
        tracks=None,
        files=None,
        roots=None,
        manual=None,
        queue=None,
        commands=None,
        fail=None,
    ) -> None:
        self.albums_data = list(albums or [])
        self.tracks_data = dict(tracks or {})
        self.files_data = dict(files or {})
        self.roots = [{"path": "/library/music"}] if roots is None else list(roots)
        self.manual = dict(manual or {})
        self.queue = list(queue or [])
        self.commands_data = list(commands or [])
        self.fail = set(fail or [])
        self.calls: list[tuple] = []
        self.artists_data: list[dict] | None = None

    def close(self) -> None:
        return None

    def ping(self) -> dict:
        self.calls.append(("ping",))
        if "ping" in self.fail:
            raise RuntimeError("down")
        return {"version": "2"}

    def root_folders(self) -> list:
        self.calls.append(("rootfolder",))
        if "rootfolder" in self.fail:
            raise RuntimeError("no roots")
        return list(self.roots)

    def albums(self) -> list:
        self.calls.append(("album",))
        if "album" in self.fail:
            raise RuntimeError("no albums")
        return list(self.albums_data)

    def artists(self) -> list:
        self.calls.append(("artist",))
        if "artist" in self.fail:
            raise RuntimeError("no artists")
        if self.artists_data is not None:
            return [dict(item) for item in self.artists_data]
        seen = {}
        for album in self.albums_data:
            artist = album.get("artist") if isinstance(album.get("artist"), dict) else {}
            artist_id = int(album.get("artistId") or artist.get("id") or 1)
            name = artist.get("artistName") or album.get("artistName") or "Unknown"
            seen[artist_id] = {
                "id": artist_id,
                "artistName": name,
                "foreignArtistId": "",
                "sortName": name,
                "path": "",
                "rootFolderPath": "",
            }
        return list(seen.values())

    def _filtered_album(self, album: dict) -> dict:
        row = dict(album)
        row.pop("artist", None)
        row.pop("artistName", None)
        return row

    def album_by_id(self, album_id: int):
        self.calls.append(("album_by_id", int(album_id)))
        for album in self.albums_data:
            if int(album.get("id") or 0) == int(album_id):
                return dict(album)
        return None

    def albums_by_foreign_id(self, foreign_album_id: str) -> list:
        self.calls.append(("album_foreign", foreign_album_id))
        wanted = (foreign_album_id or "").casefold()
        found = []
        for album in self.albums_data:
            keys = {
                str(album.get("foreignAlbumId") or "").casefold(),
                str(album.get("foreignReleaseId") or "").casefold(),
            }
            if wanted in keys:
                found.append(self._filtered_album(album))
        return found

    def albums_for_artist(self, artist_id: int) -> list:
        self.calls.append(("album_artist", int(artist_id)))
        found = []
        for album in self.albums_data:
            artist = album.get("artist") if isinstance(album.get("artist"), dict) else {}
            current = int(album.get("artistId") or artist.get("id") or 1)
            if current == int(artist_id):
                found.append(self._filtered_album(album))
        return found

    def tracks_for_album(self, album_id: int) -> list:
        self.calls.append(("track", album_id))
        if "track" in self.fail:
            raise RuntimeError("no tracks")
        return list(self.tracks_data.get(int(album_id), []))

    def track_files_for_album(self, album_id: int) -> list:
        self.calls.append(("trackFile", album_id))
        if "trackFile" in self.fail:
            raise RuntimeError("no files")
        return list(self.files_data.get(int(album_id), []))

    def manual_import(self, folder: str) -> list:
        self.calls.append(("manualimport", folder))
        if "manualimport" in self.fail:
            raise RuntimeError("no manual")
        if folder in self.manual:
            return list(self.manual[folder])
        for key, rows in self.manual.items():
            if Path(str(key)).name == Path(str(folder).replace("\\", "/")).name:
                return list(rows)
        return []

    def queue_records(self) -> list:
        self.calls.append(("queue",))
        return list(self.queue)

    def commands(self) -> list:
        self.calls.append(("command",))
        return list(self.commands_data)


def album_row(album_id=10, artist="Adele", title="21") -> dict:
    return {
        "id": album_id,
        "title": title,
        "foreignAlbumId": GROUP,
        "foreignReleaseId": REL,
        "artistId": 1,
        "artist": {"id": 1, "artistName": artist},
        "releases": [{"foreignReleaseId": REL}],
    }


def track_row(track_id=1, *, recording=REC_A, foreign_track=TRACK_FOREIGN, has_file=True, file_id=50, album_id=10) -> dict:
    return {
        "id": track_id,
        "albumId": album_id,
        "title": "Rolling",
        "hasFile": has_file,
        "foreignRecordingId": recording,
        "foreignTrackId": foreign_track,
        "trackFileId": file_id,
    }


def file_row(path: Path, *, file_id=50, quality="FLAC", bitrate="") -> dict:
    return {
        "id": file_id,
        "path": str(path),
        "quality": {"quality": {"name": quality}},
        "mediaInfo": {"audioBitRate": bitrate},
        "trackId": 1,
    }


def future_now():
    return time.time() + 3600


def scan_with(worker, client, **kwargs):
    scanner = CleanupScanner(worker.cfg, worker, clients={"Home": client}, now=future_now)
    return scanner.scan(**kwargs)


def library_copy(tmp_path: Path, name="Rolling.flac") -> Path:
    folder = tmp_path / "library" / "Adele" / "21"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"library")
    return path


def ready_client(tmp_path: Path, leftover: Path, *, quality="FLAC", tracks=None, files=None, manual=None, albums=None) -> FakeLidarr:
    lib = library_copy(tmp_path, leftover.name)
    folder = leftover.parent
    rows = manual
    if rows is None:
        rows = {
            str(folder): [
                {
                    "path": str(leftover),
                    "albumId": 10,
                    "tracks": [{"id": 1, "title": "Rolling"}],
                }
            ]
        }
    return FakeLidarr(
        albums=albums or [album_row()],
        tracks={10: tracks or [track_row()]},
        files={10: files or [file_row(lib, quality=quality)]},
        roots=[{"path": str(tmp_path / "library")}],
        manual=rows,
    )


def test_tag_reading_flac_mp3_m4a_and_disagreement(tmp_path):
    flac = write_flac(tmp_path / "a.flac", recording=REC_A)
    ids = read_tag_ids(flac)
    assert REC_A in ids.recording_ids
    assert REL in ids.release_ids
    assert not ids.disagree

    mp3 = write_mp3(tmp_path / "a.mp3", recording=REC_A, ufid=REC_A)
    ids = read_tag_ids(mp3)
    assert REC_A in ids.recording_ids
    assert not ids.disagree

    clash = write_mp3(tmp_path / "b.mp3", recording=REC_A, ufid=REC_B)
    ids = read_tag_ids(clash)
    assert ids.disagree

    m4a = write_m4a(tmp_path / "a.m4a", recording=REC_A)
    ids = read_tag_ids(m4a)
    assert REC_A in ids.recording_ids
    assert GROUP in ids.group_ids

    two = write_flac(tmp_path / "two.flac", recording=REC_A, extra_recording=REC_B)
    assert read_tag_ids(two).disagree


def test_foreign_track_id_fallback_needs_same_album(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording="", release=REL, group=GROUP))
    # Put the release-track id in MUSICBRAINZ_TRACKID so fallback can see it
    # after foreignRecordingId misses.
    from mutagen.flac import FLAC

    audio = FLAC(leftover)
    audio["MUSICBRAINZ_TRACKID"] = TRACK_FOREIGN
    audio.save()
    aged(leftover)
    client = ready_client(
        tmp_path,
        leftover,
        tracks=[track_row(recording=REC_A, foreign_track=TRACK_FOREIGN)],
        manual={str(folder): []},
    )
    result = scan_with(worker, client)
    assert result.error == ""
    item = result.items[0]
    assert item.candidate
    worker.close()


def test_exact_match_is_candidate_and_partial_bonus_kept(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    matched = aged(write_flac(folder / "01 Rolling.flac", recording=REC_A))
    bonus = aged(write_flac(folder / "02 Bonus.flac", recording=REC_B, release=REL, group=GROUP))
    lib = library_copy(tmp_path)
    client = FakeLidarr(
        albums=[album_row()],
        tracks={10: [track_row(), track_row(track_id=2, recording=REC_B, has_file=False, file_id=0)]},
        files={10: [file_row(lib)]},
        roots=[{"path": str(tmp_path / "library")}],
        manual={
            str(folder): [
                {"path": str(matched), "albumId": 10, "tracks": [{"id": 1}]},
                {"path": str(bonus), "albumId": 10, "tracks": [{"id": 2}]},
            ]
        },
    )
    result = scan_with(worker, client)
    by_name = {item.path.name: item for item in result.items}
    assert by_name["01 Rolling.flac"].candidate
    assert by_name["01 Rolling.flac"].checked
    assert by_name["01 Rolling.flac"].artist == "Adele"
    assert not by_name["02 Bonus.flac"].candidate
    worker.close()


def test_higher_quality_and_unknown_quality_are_kept(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    lib = library_copy(tmp_path, "Rolling.mp3")
    client = ready_client(tmp_path, leftover, files=[file_row(lib, quality="MP3-192")])
    result = scan_with(worker, client)
    assert not result.items[0].candidate
    assert "Higher quality" in result.items[0].reason

    unknown = library_copy(tmp_path, "other.bin")
    client = ready_client(tmp_path, leftover, files=[file_row(unknown, quality="Unknown")])
    result = scan_with(worker, client)
    assert not result.items[0].candidate
    worker.close()


def test_tag_manualimport_disagreement_and_library_identity(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    lib = library_copy(tmp_path)
    client = ready_client(
        tmp_path,
        leftover,
        tracks=[track_row(), track_row(track_id=2, recording=REC_B, file_id=51)],
        files=[file_row(lib), file_row(library_copy(tmp_path, "x.flac"), file_id=51)],
        manual={str(folder): [{"path": str(leftover), "albumId": 10, "tracks": [{"id": 2}]}]},
    )
    result = scan_with(worker, client)
    assert not result.items[0].candidate
    assert "disagree" in result.items[0].reason.casefold()

    client = ready_client(tmp_path, leftover, files=[file_row(leftover)])
    result = scan_with(worker, client)
    assert not result.items[0].candidate

    missing = tmp_path / "library" / "Adele" / "21" / "gone.flac"
    missing.parent.mkdir(parents=True, exist_ok=True)
    client = ready_client(tmp_path, leftover, files=[file_row(missing)])
    result = scan_with(worker, client)
    assert not result.items[0].candidate
    worker.close()


def test_sidecars_and_review_group_are_unchecked(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    cover = folder / "cover.jpg"
    cover.write_bytes(b"img")
    aged(cover)
    review = worker.cfg.complete_dir / "Review" / "Adele - 21"
    review.mkdir(parents=True)
    reviewed = aged(write_flac(review / "Rolling.flac", recording=REC_A))
    lib = library_copy(tmp_path)
    client = FakeLidarr(
        albums=[album_row()],
        tracks={10: [track_row()]},
        files={10: [file_row(lib)]},
        roots=[{"path": str(tmp_path / "library")}],
        manual={
            str(folder): [{"path": str(leftover), "albumId": 10, "tracks": [{"id": 1}]}],
            str(review): [{"path": str(reviewed), "albumId": 10, "tracks": [{"id": 1}]}],
        },
    )
    result = scan_with(worker, client)
    by_path = {item.path: item for item in result.items}
    assert by_path[leftover].candidate and by_path[leftover].checked
    assert by_path[cover].candidate
    assert by_path[cover].checked is False
    assert by_path[reviewed].group == "review"
    assert by_path[reviewed].checked is False

    bonus = aged(write_flac(folder / "Bonus.flac", recording=REC_B))
    client.tracks_data[10] = [track_row(), track_row(track_id=2, recording=REC_B, has_file=False, file_id=0)]
    client.manual[str(folder)].append({"path": str(bonus), "albumId": 10, "tracks": [{"id": 2}]})
    result = scan_with(worker, client)
    sidecar = next(item for item in result.items if item.path == cover)
    assert sidecar.candidate is False
    worker.close()


def test_year_stamp_and_track_job_protect_folders(tmp_path):
    worker = make_worker(tmp_path)
    year = worker.cfg.complete_dir / "Adele - 21 (2011)"
    year.mkdir()
    leftover = aged(write_flac(year / "Rolling.flac", recording=REC_A))
    worker.store.upsert(10, "Adele", "21", "staged", "not-a-path")
    client = ready_client(tmp_path, leftover)
    result = scan_with(worker, client)
    assert result.items[0].reason == "Active work"

    worker.store.upsert(10, "Adele", "21", "imported", "done")
    worker.store.upsert_track(99, 10, "Adele", "Rolling", "downloading", "detail-path")
    result = scan_with(worker, client)
    assert result.items[0].reason == "Active work"

    worker.store.upsert_track(99, 10, "Adele", "Rolling", "imported", "")
    worker.store.upsert_track(100, None, "Adele", "Rolling", "staged", "")
    prefix = worker.cfg.complete_dir / f"{safe_name('Adele')} - Loose"
    prefix.mkdir()
    other = aged(write_flac(prefix / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, other)
    result = scan_with(worker, client)
    kept = next(item for item in result.items if item.path == other)
    assert kept.reason == "Active work"
    worker.close()


def test_converting_step_refuses_removal_and_import_thread_holds_root(tmp_path, monkeypatch):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, leftover)
    result = scan_with(worker, client)
    assert result.items[0].candidate
    worker.control.stop()
    worker.step = Step(kind="converting", artist="Adele", album="21")
    outcome = remove_selected(worker.cfg, worker, result, [leftover], clients={"Home": client}, now=future_now)
    assert "Stop or pause" in outcome.error
    assert leftover.exists()

    hold = threading.Event()
    thread = threading.Thread(target=hold.wait, daemon=True)
    thread.start()
    worker._import_thread = thread
    worker._import_paths.clear()
    worker.step = Step(kind="idle")
    result = scan_with(worker, client)
    assert result.items == []
    assert "importing" in result.error.casefold() or "scan again" in result.error.casefold()
    hold.set()
    thread.join(timeout=1)
    worker.close()


def test_ctime_catches_fresh_copy_and_bridge_fail_closed(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = write_flac(folder / "Rolling.flac", recording=REC_A)
    old = time.time() - 3600
    os.utime(leftover, (old, old))
    assert recently_written(leftover)
    client = ready_client(tmp_path, leftover)
    scanner = CleanupScanner(worker.cfg, worker, clients={"Home": client})
    result = scanner.scan()
    assert result.items[0].reason == "Written recently"

    aged_file = aged(leftover)
    remote = r"D:\Media\Soulseek"
    worker.cfg = replace(worker.cfg, bridge_enabled=True, bridge_remote_path=remote)
    db = Path(worker.cfg.state_db).with_name(Path(worker.cfg.state_db).stem + "-bridge.sqlite3")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE bridge_grabs (hash TEXT PRIMARY KEY, payload TEXT NOT NULL, torrent BLOB)")
    payload = {
        "hash": "abc",
        "state": "downloading",
        "content_path": remote + "\\Adele - 21",
        "save_path": remote,
    }
    conn.execute("INSERT INTO bridge_grabs(hash, payload, torrent) VALUES(?, ?, ?)", ("abc", json.dumps(payload), None))
    conn.commit()
    conn.close()
    mapped = reverse_map(remote + "\\Adele - 21", worker.cfg.complete_dir, remote)
    assert mapped == folder
    result = scan_with(worker, client)
    assert result.items[0].reason == "Active work"

    db.write_text("not a database", encoding="utf-8")
    result = scan_with(worker, client)
    assert "Bridge" in result.error
    worker.control.stop()
    worker.step = Step(kind="idle")
    scan = scan_with(worker, client)
    # scan failed, fabricate a previous good scan object by restoring db? removal must refuse
    from cleanup import ScanResult, CleanupItem, FileStat

    fake = ScanResult(started_at=future_now(), root=worker.cfg.complete_dir, items=[])
    outcome = remove_selected(worker.cfg, worker, fake, [aged_file], clients={"Home": client}, now=future_now)
    assert outcome.error
    worker.close()


def test_multi_instance_agreement_and_root_overlap(tmp_path):
    worker = make_worker(tmp_path)
    worker.cfg = replace(
        worker.cfg,
        lidarr_instances=[
            {"name": "Home", "url": "http://home", "api_key": "a", "scan_path": str(worker.cfg.complete_dir)},
            {"name": "Cabin", "url": "http://cabin", "api_key": "b", "scan_path": str(worker.cfg.complete_dir)},
        ],
    )
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    home = ready_client(tmp_path, leftover)
    cabin = ready_client(tmp_path, leftover)
    scanner = CleanupScanner(worker.cfg, worker, clients={"Home": home, "Cabin": cabin}, now=future_now)
    result = scanner.scan()
    assert result.items[0].candidate

    cabin.tracks_data[10] = [track_row(has_file=False)]
    result = scanner.scan()
    assert not result.items[0].candidate

    home.roots = [{"path": str(worker.cfg.complete_dir)}]
    result = scanner.scan()
    assert "overlaps" in result.error
    worker.close()


def test_manualimport_uses_bridge_remote_path_fallback(tmp_path):
    worker = make_worker(tmp_path)
    remote = r"D:\Media\Soulseek"
    worker.cfg = replace(worker.cfg, lidarr_scan_path="", bridge_remote_path=remote)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    mapped = remote + "\\Adele - 21"
    lib = library_copy(tmp_path)
    client = FakeLidarr(
        albums=[album_row()],
        tracks={10: [track_row()]},
        files={10: [file_row(lib)]},
        roots=[{"path": str(tmp_path / "library")}],
        manual={mapped: [{"path": mapped + "\\Rolling.flac", "albumId": 10, "tracks": [{"id": 1}]}]},
    )
    result = scan_with(worker, client)
    assert result.error == ""
    assert result.items[0].candidate
    folders = [call[1] for call in client.calls if call[0] == "manualimport"]
    assert any(remote.replace("\\", "\\") in item or "Adele - 21" in item for item in folders)
    worker.close()


def test_predelete_recheck_expiry_and_changed_file(tmp_path, monkeypatch):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    lib = library_copy(tmp_path)
    client = ready_client(tmp_path, leftover, files=[file_row(lib)])
    monkeypatch.setattr("cleanup.recycle_bin_available", lambda _root: True)
    result = scan_with(worker, client)
    worker.control.stop()
    worker.step = Step(kind="idle")

    monkeypatch.setattr("cleanup.recycle_precheck", lambda *args, **kwargs: None)
    recycled = []

    def fake_recycle(path, root):
        recycled.append(path)
        path.unlink()

    lib.unlink()
    outcome = remove_selected(
        worker.cfg, worker, result, [leftover], clients={"Home": client}, recycler=fake_recycle, now=future_now
    )
    assert leftover.exists()
    assert not recycled
    assert outcome.skipped or outcome.error

    lib.write_bytes(b"library")
    result = scan_with(worker, client)
    leftover.write_bytes(leftover.read_bytes() + b"x")
    aged(leftover)
    outcome = remove_selected(
        worker.cfg, worker, result, [leftover], clients={"Home": client}, recycler=fake_recycle, now=future_now
    )
    assert leftover.exists()
    assert any("changed" in reason.casefold() for _path, reason in outcome.skipped)

    result.started_at = time.time() - 31 * 60
    result.finished_at = time.time() - 31 * 60
    outcome = remove_selected(
        worker.cfg, worker, result, [leftover], clients={"Home": client}, recycler=fake_recycle, now=time.time
    )
    assert "expired" in outcome.error.casefold()
    worker.close()


def test_scan_records_finished_at(tmp_path, monkeypatch):
    worker, leftover, client, result, _folder = _ready_removal(tmp_path, monkeypatch, recycle=True)
    assert leftover.exists()
    assert result.finished_at is not None
    assert result.finished_at >= result.started_at
    assert not result.expired(result.finished_at)
    worker.close()


def test_long_scan_is_not_expired_when_finished_recently(tmp_path, monkeypatch):
    worker, leftover, client, result, _folder = _ready_removal(tmp_path, monkeypatch, recycle=True)
    monkeypatch.setattr("cleanup.recycle_precheck", lambda *args, **kwargs: None)
    recycled = []

    def fake_recycle(path, root):
        recycled.append(path)
        path.unlink()

    now = future_now()
    result.started_at = now - 45 * 60
    result.finished_at = now - 60
    assert not result.expired(now)
    outcome = remove_selected(
        worker.cfg,
        worker,
        result,
        [leftover],
        clients={"Home": client},
        recycler=fake_recycle,
        now=future_now,
    )
    assert not leftover.exists()
    assert recycled == [leftover]
    assert outcome.error == ""
    worker.close()


def test_scan_expires_thirty_minutes_after_finished_at(tmp_path, monkeypatch):
    worker, leftover, client, result, _folder = _ready_removal(tmp_path, monkeypatch, recycle=True)
    monkeypatch.setattr("cleanup.recycle_precheck", lambda *args, **kwargs: None)
    recycled = []

    def fake_recycle(path, root):
        recycled.append(path)
        path.unlink()

    now = future_now()
    result.started_at = now - 45 * 60
    result.finished_at = now - 31 * 60
    assert result.expired(now)
    outcome = remove_selected(
        worker.cfg,
        worker,
        result,
        [leftover],
        clients={"Home": client},
        recycler=fake_recycle,
        now=future_now,
    )
    assert leftover.exists()
    assert not recycled
    assert "expired" in outcome.error.casefold()
    worker.close()


def test_expiry_falls_back_to_started_at_when_finished_at_missing():
    from cleanup import ScanResult

    now = time.time()
    fresh = ScanResult(started_at=now - 60, root=Path("."), finished_at=None)
    stale = ScanResult(started_at=now - 31 * 60, root=Path("."), finished_at=None)
    assert not fresh.expired(now)
    assert stale.expired(now)


def test_prune_empty_folders_stays_inside_complete_dir(tmp_path):
    root = tmp_path / "complete"
    root.mkdir()
    empty = root / "Adele - 21"
    empty.mkdir()
    review = root / "Review"
    review.mkdir()
    nested = review / "Adele - 21"
    nested.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    prune_empty_folders(root)
    assert root.is_dir()
    assert review.is_dir()
    assert not empty.exists()
    assert not nested.exists()
    assert outside.is_dir()


def test_unreachable_instance_refuses_scan(tmp_path):
    worker = make_worker(tmp_path)
    client = FakeLidarr(fail={"ping"})
    result = scan_with(worker, client)
    assert result.error
    worker.close()


def test_format_size_helper():
    assert format_size(0) == "0 B"
    assert "0 candidate file(s), 0 B reclaimable." == f"{0} candidate file(s), {format_size(0)} reclaimable."
    assert "KB" in format_size(2048) or format_size(2048).endswith("KB")


def _write_bridge_grab(worker, *, state: str, content_path: str, save_path: str = "") -> Path:
    db = Path(worker.cfg.state_db).with_name(Path(worker.cfg.state_db).stem + "-bridge.sqlite3")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE IF NOT EXISTS bridge_grabs (hash TEXT PRIMARY KEY, payload TEXT NOT NULL, torrent BLOB)")
    payload = {"hash": "abc", "state": state, "content_path": content_path, "save_path": save_path or content_path}
    conn.execute("INSERT OR REPLACE INTO bridge_grabs(hash, payload, torrent) VALUES(?, ?, ?)", ("abc", json.dumps(payload), None))
    conn.commit()
    conn.close()
    return db


def test_paused_up_grab_keeps_imported_leftover_and_blocks_removal(tmp_path, monkeypatch):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, leftover)
    result = scan_with(worker, client)
    assert result.items[0].candidate
    worker.cfg = replace(worker.cfg, bridge_enabled=True)
    _write_bridge_grab(worker, state="pausedUP", content_path=str(folder))
    kept = scan_with(worker, client)
    assert kept.items[0].candidate is False
    assert kept.items[0].reason == "Active work"
    worker.control.stop()
    worker.step = Step(kind="idle")
    monkeypatch.setattr("cleanup.recycle_precheck", lambda *args, **kwargs: None)
    outcome = remove_selected(worker.cfg, worker, result, [leftover], clients={"Home": client}, now=future_now)
    assert leftover.exists()
    assert outcome.error
    worker.close()


def test_library_copy_inside_complete_dir_is_kept(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    library = worker.cfg.complete_dir / "Imported" / "Rolling.flac"
    library.parent.mkdir()
    library.write_bytes(b"library")
    client = ready_client(tmp_path, leftover, files=[file_row(library)])
    result = scan_with(worker, client)
    item = next(row for row in result.items if row.path == leftover)
    assert item.candidate is False
    assert "complete folder" in item.reason.casefold()
    worker.close()


def test_disc_subfolder_keeps_job_queue_and_bridge_protection(tmp_path):
    worker = make_worker(tmp_path)
    album = worker.cfg.complete_dir / "Adele - 21"
    disc = album / "CD1"
    disc.mkdir(parents=True)
    leftover = aged(write_flac(disc / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, leftover)
    worker.store.upsert(10, "Adele", "21", "staged", "not-a-path")
    result = scan_with(worker, client)
    assert next(item for item in result.items if item.path == leftover).reason == "Active work"

    worker.store.upsert(10, "Adele", "21", "imported", "done")
    client.queue = [{"outputPath": str(disc)}]
    result = scan_with(worker, client)
    assert next(item for item in result.items if item.path == leftover).reason == "Active work"

    client.queue = []
    worker.cfg = replace(worker.cfg, bridge_enabled=True)
    _write_bridge_grab(worker, state="downloading", content_path=str(disc))
    result = scan_with(worker, client)
    assert next(item for item in result.items if item.path == leftover).reason == "Active work"
    worker.close()


def test_multidisc_sidecar_eligibility_and_pre_removal_recheck(tmp_path, monkeypatch):
    worker = make_worker(tmp_path)
    album = worker.cfg.complete_dir / "Adele - 21"
    cd1 = album / "CD1"
    cd2 = album / "CD2"
    cd1.mkdir(parents=True)
    cd2.mkdir()
    first = aged(write_flac(cd1 / "Rolling.flac", recording=REC_A))
    cover = album / "cover.jpg"
    cover.write_bytes(b"img")
    aged(cover)
    lib = library_copy(tmp_path)
    client = FakeLidarr(
        albums=[album_row()],
        tracks={10: [track_row()]},
        files={10: [file_row(lib)]},
        roots=[{"path": str(tmp_path / "library")}],
        manual={
            str(cd1): [{"path": str(first), "albumId": 10, "tracks": [{"id": 1}]}],
        },
    )
    result = scan_with(worker, client)
    sidecar = next(item for item in result.items if item.path == cover)
    assert sidecar.candidate is True
    assert sidecar.checked is False

    bonus = aged(write_flac(cd2 / "Bonus.flac", recording=REC_B))
    client.tracks_data[10] = [track_row(), track_row(track_id=2, recording=REC_B, has_file=False, file_id=0)]
    client.manual[str(cd2)] = [{"path": str(bonus), "albumId": 10, "tracks": [{"id": 2}]}]
    result = scan_with(worker, client)
    sidecar = next(item for item in result.items if item.path == cover)
    assert sidecar.candidate is False

    client.tracks_data[10] = [track_row()]
    client.manual.pop(str(cd2), None)
    bonus.unlink()
    result = scan_with(worker, client)
    sidecar = next(item for item in result.items if item.path == cover)
    assert sidecar.candidate is True
    aged(write_flac(cd2 / "Bonus.flac", recording=REC_B))
    client.tracks_data[10] = [track_row(), track_row(track_id=2, recording=REC_B, has_file=False, file_id=0)]
    worker.control.stop()
    worker.step = Step(kind="idle")
    monkeypatch.setattr("cleanup.recycle_bin_available", lambda _root: True)
    result.delete_mode = "recycle"
    monkeypatch.setattr("cleanup.recycle_precheck", lambda *args, **kwargs: None)
    recycled = []

    def fake_recycle(path, root):
        recycled.append(path)
        path.unlink()

    outcome = remove_selected(
        worker.cfg, worker, result, [cover], clients={"Home": client}, recycler=fake_recycle, now=future_now
    )
    assert cover.exists()
    assert not recycled
    assert outcome.skipped
    worker.close()


def test_empty_rootfolder_list_refuses_scan(tmp_path):
    worker = make_worker(tmp_path)
    client = FakeLidarr(roots=[], albums=[album_row()])
    result = scan_with(worker, client)
    assert "root folder" in result.error.casefold()
    worker.close()


def test_recycle_error_does_not_prune_empty_folders(tmp_path, monkeypatch):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, leftover)
    monkeypatch.setattr("cleanup.recycle_bin_available", lambda _root: True)
    result = scan_with(worker, client)
    worker.control.stop()
    worker.step = Step(kind="idle")
    monkeypatch.setattr("cleanup.recycle_precheck", lambda *args, **kwargs: None)

    def boom(_path, _root):
        from recycle import RecycleError, RECYCLE_UNAVAILABLE

        raise RecycleError(RECYCLE_UNAVAILABLE)

    outcome = remove_selected(
        worker.cfg, worker, result, [leftover], clients={"Home": client}, recycler=boom, now=future_now
    )
    assert outcome.error
    assert leftover.exists()
    assert folder.is_dir()
    worker.close()


def _ready_removal(tmp_path, monkeypatch, *, recycle: bool):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, leftover)
    monkeypatch.setattr("cleanup.recycle_bin_available", lambda _root, recycle=recycle: recycle)
    result = scan_with(worker, client)
    worker.control.stop()
    worker.step = Step(kind="idle")
    return worker, leftover, client, result, folder


def test_recycle_failure_never_falls_back_to_unlink(tmp_path, monkeypatch):
    worker, leftover, client, result, _folder = _ready_removal(tmp_path, monkeypatch, recycle=True)
    monkeypatch.setattr("cleanup.recycle_precheck", lambda *args, **kwargs: None)
    unlinked = []
    monkeypatch.setattr("cleanup.os.unlink", lambda path: unlinked.append(path))

    def boom(_path, _root):
        from recycle import RecycleError, RECYCLE_UNVERIFIED

        raise RecycleError(RECYCLE_UNVERIFIED)

    outcome = remove_selected(
        worker.cfg, worker, result, [leftover], clients={"Home": client}, recycler=boom, now=future_now
    )
    assert leftover.exists()
    assert not unlinked
    assert outcome.error
    worker.close()


def test_unavailable_recycle_bin_refuses_default_recycle_mode(tmp_path, monkeypatch):
    worker, leftover, client, result, _folder = _ready_removal(tmp_path, monkeypatch, recycle=False)
    assert result.delete_mode == "permanent"
    outcome = remove_selected(worker.cfg, worker, result, [leftover], clients={"Home": client}, now=future_now)
    assert leftover.exists()
    assert "permanent" in outcome.error.casefold()
    worker.close()


def test_explicit_permanent_delete_unlinks_without_chmod(tmp_path, monkeypatch):
    worker, leftover, client, result, folder = _ready_removal(tmp_path, monkeypatch, recycle=False)
    chmod_calls = []
    monkeypatch.setattr("cleanup.os.chmod", lambda *args, **kwargs: chmod_calls.append(args))
    outcome = remove_selected(
        worker.cfg,
        worker,
        result,
        [leftover],
        clients={"Home": client},
        now=future_now,
        delete_mode="permanent",
    )
    assert not leftover.exists()
    assert outcome.recycled == [leftover]
    assert outcome.delete_mode == "permanent"
    assert not chmod_calls

    folder.mkdir(exist_ok=True)
    leftover2 = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    result = scan_with(worker, client)
    chmod_calls.clear()

    def boom(path):
        raise PermissionError("read-only")

    monkeypatch.setattr("cleanup.os.unlink", boom)
    outcome = remove_selected(
        worker.cfg,
        worker,
        result,
        [leftover2],
        clients={"Home": client},
        now=future_now,
        delete_mode="permanent",
    )
    assert leftover2.exists()
    assert folder.is_dir()
    assert outcome.error
    assert not chmod_calls
    worker.close()


def test_scan_remove_availability_mismatch_requires_rescan(tmp_path, monkeypatch):
    worker, leftover, client, result, _folder = _ready_removal(tmp_path, monkeypatch, recycle=True)
    monkeypatch.setattr("cleanup.recycle_bin_available", lambda _root: False)
    outcome = remove_selected(
        worker.cfg, worker, result, [leftover], clients={"Home": client}, now=future_now, delete_mode="recycle"
    )
    assert leftover.exists()
    assert "scan again" in outcome.error.casefold()
    worker.close()


def test_available_recycle_bin_refuses_permanent_mode(tmp_path, monkeypatch):
    worker, leftover, client, result, _folder = _ready_removal(tmp_path, monkeypatch, recycle=True)
    outcome = remove_selected(
        worker.cfg,
        worker,
        result,
        [leftover],
        clients={"Home": client},
        now=future_now,
        delete_mode="permanent",
    )
    assert leftover.exists()
    assert "permanent" in outcome.error.casefold()
    worker.close()


def test_library_inside_other_instance_scan_path_is_kept(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    cabin = r"Z:\Cabin Imports"
    worker.cfg = replace(
        worker.cfg,
        lidarr_instances=[
            {"name": "Home", "url": "http://home", "api_key": "a", "scan_path": str(worker.cfg.complete_dir)},
            {"name": "Cabin", "url": "http://cabin", "api_key": "b", "scan_path": cabin},
        ],
    )
    library = Path(cabin.replace("\\", "/"))  # unused; path compared as text
    lib_path = cabin + "\\Adele - 21\\Rolling.flac"
    client = ready_client(tmp_path, leftover, files=[file_row(Path(lib_path))])
    # file_row uses Path which may rewrite; set the Lidarr path explicitly
    client.files_data[10][0]["path"] = lib_path
    scanner = CleanupScanner(worker.cfg, worker, clients={"Home": client, "Cabin": client}, now=future_now)
    result = scanner.scan()
    item = next(row for row in result.items if row.path == leftover)
    assert item.candidate is False
    from cleanup import library_inside_scan_root

    assert library_inside_scan_root(lib_path, worker.cfg)
    worker.close()
    del library


def test_refresh_artist_does_not_protect_complete_but_import_commands_do(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "112 - Q Mike Slim Daron (2017)"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, leftover)
    client.commands_data = [{"name": "RefreshArtist", "status": "started"}]
    result = scan_with(worker, client)
    assert result.items[0].reason != "Active work"
    assert result.items[0].candidate

    client.commands_data = [{"name": "RssSync", "status": "started"}]
    result = scan_with(worker, client)
    assert result.items[0].candidate

    for name in ("DownloadedAlbumsScan", "ManualImport", "RenameArtist", "ProcessMonitoredDownloads", "MoveArtist", "SomeNewLidarrCommand"):
        client.commands_data = [{"name": name, "status": "started"}]
        client.calls.clear()
        result = scan_with(worker, client)
        assert result.error
        assert name in result.error
        assert result.items == []
        assert not any(call[0] == "manualimport" for call in client.calls)
    worker.close()


def test_empty_and_protected_folders_skip_manualimport(tmp_path):
    worker = make_worker(tmp_path)
    empty = worker.cfg.complete_dir / "Empty Album"
    empty.mkdir()
    art = worker.cfg.complete_dir / "Art Only"
    art.mkdir()
    (art / "cover.jpg").write_bytes(b"img")
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, leftover)
    result = scan_with(worker, client)
    folders = [call[1] for call in client.calls if call[0] == "manualimport"]
    assert folders
    assert not any("Empty Album" in item or "Art Only" in item for item in folders)
    assert result.items

    client.calls.clear()
    worker.store.upsert(10, "Adele", "21", "staged", "not-a-path")
    result = scan_with(worker, client)
    assert next(item for item in result.items if item.path == leftover).reason == "Active work"
    assert not any(call[0] == "manualimport" for call in client.calls)
    worker.close()


def test_large_scan_stays_linear_and_drops_raw_payloads(tmp_path):
    worker = make_worker(tmp_path)
    for index in range(1000):
        folder = worker.cfg.complete_dir / f"Artist - Album {index}"
        folder.mkdir()
        aged(write_flac(folder / "01.flac", recording=REC_A))
    client = FakeLidarr(
        albums=[album_row()],
        tracks={10: [track_row()]},
        files={10: [file_row(library_copy(tmp_path))]},
        roots=[{"path": str(tmp_path / "library")}],
        manual={},
    )
    started = time.time()
    result = scan_with(worker, client)
    elapsed = time.time() - started
    assert result.error == ""
    assert len(result.items) == 1000
    assert elapsed < 45
    manual_calls = [call for call in client.calls if call[0] == "manualimport"]
    assert len(manual_calls) <= 3000
    worker.close()


def test_scan_and_remove_never_fetch_unfiltered_albums(tmp_path, monkeypatch):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, leftover)
    result = scan_with(worker, client)
    assert result.items[0].candidate
    assert not any(call[0] == "album" for call in client.calls)
    assert any(call[0] == "artist" for call in client.calls)
    worker.control.stop()
    worker.step = Step(kind="idle")
    monkeypatch.setattr("cleanup.recycle_bin_available", lambda _root: True)
    result.delete_mode = "recycle"
    monkeypatch.setattr("cleanup.recycle_precheck", lambda *args, **kwargs: None)
    client.calls.clear()
    remove_selected(
        worker.cfg,
        worker,
        result,
        [leftover],
        clients={"Home": client},
        recycler=lambda path, root: path.unlink(),
        now=future_now,
    )
    assert not any(call[0] == "album" for call in client.calls)
    worker.close()


def test_lazy_album_lookups_cache_hits_and_misses(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    first = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    second = aged(write_flac(folder / "Rolling2.flac", recording=REC_A))
    client = ready_client(tmp_path, first)
    client.manual[str(folder)].append({"path": str(second), "albumId": 10, "tracks": [{"id": 1}]})
    result = scan_with(worker, client)
    assert all(item.candidate for item in result.items if item.kind == "audio")
    foreign = [call for call in client.calls if call[0] == "album_foreign"]
    assert foreign
    assert len(foreign) == len(set(foreign))
    worker.close()

    (tmp_path / "miss").mkdir()
    worker = make_worker(tmp_path / "miss")
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording="", release="", group=""))
    aged(write_flac(folder / "Rolling2.flac", recording="", release="", group=""))
    client = ready_client(tmp_path / "miss", leftover, manual={str(folder): []})
    result = scan_with(worker, client)
    assert all(not item.candidate for item in result.items if item.kind == "audio")
    artist_calls = [call for call in client.calls if call[0] == "album_artist"]
    assert len(artist_calls) == 1
    worker.close()


def test_walk_cancels_reports_progress_and_skips_symlinks(tmp_path):
    worker = make_worker(tmp_path)
    root = worker.cfg.complete_dir
    for index in range(8):
        folder = root / f"Artist - Album {index}"
        folder.mkdir()
        aged(write_flac(folder / "01.flac", recording=REC_A))
    outside = tmp_path / "outside.flac"
    outside.write_bytes(b"x")
    (root / "link.flac").symlink_to(outside)
    scanner = CleanupScanner(worker.cfg, worker, clients={"Home": FakeLidarr()}, now=future_now)
    progress = []
    files = scanner._walk(root, on_progress=lambda done, total, name: progress.append(name))
    assert all(path.name != "link.flac" for path in files)
    assert any(path.suffix == ".flac" for path in files)
    sized = next(path for path in files if path.suffix == ".flac")
    assert sized.stat().st_size > 0
    assert progress
    assert any("Scanning folders" in name for name in progress)

    seen = {"n": 0}

    def should_cancel():
        seen["n"] += 1
        return seen["n"] > 2

    started = time.time()
    try:
        scanner._walk(root, should_cancel=should_cancel)
        cancelled = False
    except Exception as exc:
        cancelled = "cancel" in str(exc).casefold() or exc.__class__.__name__ == "CleanupCancelled"
    assert cancelled
    assert time.time() - started < 2
    worker.close()


def test_global_lidarr_command_short_circuits_without_walking(tmp_path, monkeypatch):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, folder / "Rolling.flac")
    client.commands_data = [
        {"name": "RescanFolders", "status": "started"},
        {"name": "ProcessMonitoredDownloads", "status": "queued"},
    ]
    walked = {"called": False}

    def boom(*_args, **_kwargs):
        walked["called"] = True
        raise AssertionError("walk should not run")

    monkeypatch.setattr(CleanupScanner, "_walk", boom)
    result = scan_with(worker, client)
    assert not walked["called"]
    assert result.items == []
    assert "RescanFolders" in result.error
    assert "ProcessMonitoredDownloads" in result.error
    worker.close()


def test_cached_realpath_resolves_symlink_and_clears_on_removal(tmp_path, monkeypatch):
    from cleanup import _REALPATH_DIR_CACHE, cached_realpath

    target = tmp_path / "real.flac"
    target.write_bytes(b"abc")
    link = tmp_path / "link.flac"
    link.symlink_to(target)
    _REALPATH_DIR_CACHE.clear()
    resolved = cached_realpath(link)
    assert Path(resolved) == target.resolve()
    assert str(link) in _REALPATH_DIR_CACHE

    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, leftover)
    result = scan_with(worker, client)
    worker.control.stop()
    worker.step = Step(kind="idle")
    _REALPATH_DIR_CACHE["stale"] = "stale"
    monkeypatch.setattr("cleanup.recycle_bin_available", lambda _root: False)
    result.delete_mode = "permanent"
    remove_selected(
        worker.cfg,
        worker,
        result,
        [leftover],
        clients={"Home": client},
        now=future_now,
        delete_mode="permanent",
    )
    assert "stale" not in _REALPATH_DIR_CACHE
    worker.close()


def test_preflight_does_not_realpath_each_artist_under_root(tmp_path, monkeypatch):
    worker = make_worker(tmp_path)
    library = tmp_path / "library"
    library.mkdir()
    client = FakeLidarr(albums=[album_row()], roots=[{"path": str(library)}])
    client.artists_data = [
        {
            "id": index,
            "artistName": f"Artist {index}",
            "foreignArtistId": "",
            "sortName": f"Artist {index}",
            "path": str(library / f"Artist {index}"),
            "rootFolderPath": str(library),
        }
        for index in range(40)
    ]
    calls = []
    real = os.path.realpath

    def counting(path):
        calls.append(str(path))
        return real(path)

    monkeypatch.setattr("cleanup.os.path.realpath", counting)
    scanner = CleanupScanner(worker.cfg, worker, clients={"Home": client}, now=future_now)
    views = scanner._open_instances()
    refuse = scanner._preflight(views, worker.cfg.complete_dir)
    assert refuse == ""
    artist_realpath = [path for path in calls if "Artist " in path]
    assert artist_realpath == []
    assert len(calls) <= 6

    overlap = FakeLidarr(albums=[album_row()], roots=[{"path": str(worker.cfg.complete_dir)}])
    scanner = CleanupScanner(worker.cfg, worker, clients={"Home": overlap}, now=future_now)
    views = scanner._open_instances()
    refuse = scanner._preflight(views, worker.cfg.complete_dir)
    assert "overlaps" in refuse
    worker.close()


def test_preflight_cancel_exits_promptly(tmp_path):
    worker = make_worker(tmp_path)
    library = tmp_path / "library"
    library.mkdir()
    client = FakeLidarr(albums=[album_row()], roots=[{"path": str(library)}])
    client.artists_data = [
        {
            "id": index,
            "artistName": f"Artist {index}",
            "path": str(library / f"Artist {index}"),
            "rootFolderPath": str(library),
        }
        for index in range(200)
    ]
    scanner = CleanupScanner(worker.cfg, worker, clients={"Home": client}, now=future_now)
    views = scanner._open_instances()
    started = time.time()
    try:
        scanner._preflight(views, worker.cfg.complete_dir, should_cancel=lambda: True)
        cancelled = False
    except Exception as exc:
        cancelled = exc.__class__.__name__ == "CleanupCancelled"
    assert cancelled
    assert time.time() - started < 1
    worker.close()


def test_filtered_album_without_artist_uses_artist_map(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording=REC_A))
    client = ready_client(tmp_path, leftover)
    result = scan_with(worker, client)
    assert result.items[0].candidate
    assert result.items[0].artist == "Adele"
    assert any(call[0] == "album_foreign" for call in client.calls)
    worker.close()


def test_paused_downloads_allow_removal_even_with_leftover_step(tmp_path, monkeypatch):
    worker, leftover, client, result, _folder = _ready_removal(tmp_path, monkeypatch, recycle=False)
    worker.control.start()
    worker.control.pause()
    worker.step = Step(kind="downloading", artist="Adele", album="21")
    hold = threading.Event()
    thread = threading.Thread(target=hold.wait, daemon=True)
    thread.start()
    assert worker.control.is_paused()
    assert thread.is_alive()
    outcome = remove_selected(
        worker.cfg,
        worker,
        result,
        [leftover],
        clients={"Home": client},
        now=future_now,
        delete_mode="permanent",
    )
    hold.set()
    thread.join(timeout=1)
    assert outcome.error == ""
    assert not leftover.exists()
    worker.close()


def test_stopped_downloads_allow_removal(tmp_path, monkeypatch):
    worker, leftover, client, result, _folder = _ready_removal(tmp_path, monkeypatch, recycle=False)
    worker.control.stop()
    worker.step = Step(kind="idle")
    outcome = remove_selected(
        worker.cfg,
        worker,
        result,
        [leftover],
        clients={"Home": client},
        now=future_now,
        delete_mode="permanent",
    )
    assert outcome.error == ""
    assert not leftover.exists()
    worker.close()


def test_running_downloads_refuse_removal(tmp_path, monkeypatch):
    worker, leftover, client, result, _folder = _ready_removal(tmp_path, monkeypatch, recycle=False)
    worker.control.start()
    worker.step = Step(kind="downloading", artist="Adele", album="21")
    outcome = remove_selected(
        worker.cfg,
        worker,
        result,
        [leftover],
        clients={"Home": client},
        now=future_now,
        delete_mode="permanent",
    )
    assert outcome.error == "Stop or pause downloads first."
    assert leftover.exists()
    worker.close()


def test_duplicate_artist_names_fail_closed(tmp_path):
    worker = make_worker(tmp_path)
    folder = worker.cfg.complete_dir / "Adele - 21"
    folder.mkdir()
    leftover = aged(write_flac(folder / "Rolling.flac", recording="", release="", group=""))
    client = ready_client(tmp_path, leftover, manual={str(folder): []})
    client.artists_data = [
        {"id": 1, "artistName": "Adele", "path": "", "rootFolderPath": ""},
        {"id": 2, "artistName": "Adele", "path": "", "rootFolderPath": ""},
    ]
    result = scan_with(worker, client)
    assert not result.items[0].candidate
    assert not any(call[0] == "album_artist" for call in client.calls)
    worker.close()

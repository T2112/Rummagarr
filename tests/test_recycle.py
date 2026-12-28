"""Recycle Bin pre-checks refuse unsafe roots and never permanently delete."""

from __future__ import annotations

from pathlib import Path

import pytest

from recycle import (
    RECYCLE_UNAVAILABLE,
    RecycleError,
    _read_i_original_path,
    _read_i_record,
    contained_in_root,
    filetime_to_unix,
    is_unc_path,
    path_too_long,
    recycle_file,
    recycle_precheck,
)


def test_unc_and_long_paths_are_refused(tmp_path, monkeypatch):
    target = tmp_path / "song.flac"
    target.write_bytes(b"abc")
    assert is_unc_path(r"\\server\share\music")
    assert is_unc_path(r"\\?\UNC\server\share\music")
    long_name = "a" * 260
    assert path_too_long(tmp_path / long_name)

    monkeypatch.setattr("recycle._is_windows", lambda: True)
    monkeypatch.setattr("recycle.drive_type_for", lambda _path: 3)
    monkeypatch.setattr("recycle.volume_guid_for", lambda _path: r"\\?\Volume{GUID}\\")
    monkeypatch.setattr("recycle.recycle_bin_disabled", lambda _guid="": False)

    with pytest.raises(RecycleError, match=RECYCLE_UNAVAILABLE):
        recycle_precheck(Path(r"\\server\share\complete"), [target])
    with pytest.raises(RecycleError, match=RECYCLE_UNAVAILABLE):
        recycle_precheck(Path(r"\\?\UNC\server\share\complete"), [target])
    too_long = tmp_path / ("b" * 260)
    with pytest.raises(RecycleError, match=RECYCLE_UNAVAILABLE):
        recycle_precheck(tmp_path, [too_long])
    assert target.exists()


def test_non_fixed_drive_and_disabled_bin_delete_nothing(tmp_path, monkeypatch):
    root = tmp_path / "complete"
    root.mkdir()
    target = root / "song.flac"
    target.write_bytes(b"abc")
    monkeypatch.setattr("recycle._is_windows", lambda: True)
    monkeypatch.setattr("recycle.volume_guid_for", lambda _path: r"\\?\Volume{GUID}\\")
    monkeypatch.setattr("recycle.drive_type_for", lambda _path: 2)  # removable
    monkeypatch.setattr("recycle.recycle_bin_disabled", lambda _guid="": False)
    with pytest.raises(RecycleError, match=RECYCLE_UNAVAILABLE):
        recycle_file(target, root)
    assert target.read_bytes() == b"abc"

    monkeypatch.setattr("recycle.drive_type_for", lambda _path: 3)
    monkeypatch.setattr("recycle.recycle_bin_disabled", lambda _guid="": True)
    with pytest.raises(RecycleError, match=RECYCLE_UNAVAILABLE):
        recycle_file(target, root)
    assert target.exists()

    def boom(_guid=""):
        raise RecycleError(RECYCLE_UNAVAILABLE)

    monkeypatch.setattr("recycle.recycle_bin_disabled", boom)
    with pytest.raises(RecycleError, match=RECYCLE_UNAVAILABLE):
        recycle_file(target, root)
    assert target.exists()


def test_symlink_outside_root_is_refused(tmp_path):
    root = tmp_path / "complete"
    root.mkdir()
    outside = tmp_path / "outside.flac"
    outside.write_bytes(b"secret")
    link = root / "link.flac"
    link.symlink_to(outside)
    assert contained_in_root(root, link) is False
    inside = root / "real.flac"
    inside.write_bytes(b"ok")
    assert contained_in_root(root, inside) is True
    nested = root / "album"
    nested.mkdir()
    song = nested / "a.flac"
    song.write_bytes(b"ok")
    assert contained_in_root(root, song) is True
    assert contained_in_root(root, outside) is False


def test_linux_recycle_refuses_and_leaves_the_file(tmp_path):
    root = tmp_path / "complete"
    root.mkdir()
    target = root / "song.flac"
    target.write_bytes(b"abc")
    with pytest.raises(RecycleError, match=RECYCLE_UNAVAILABLE):
        recycle_file(target, root)
    assert target.read_bytes() == b"abc"


def test_recycle_file_does_not_call_unlink(tmp_path, monkeypatch):
    root = tmp_path / "complete"
    root.mkdir()
    target = root / "song.flac"
    target.write_bytes(b"abc")
    monkeypatch.setattr("recycle._is_windows", lambda: True)
    monkeypatch.setattr("recycle.drive_type_for", lambda _path: 3)
    monkeypatch.setattr("recycle.volume_guid_for", lambda _path: r"\\?\Volume{GUID}\\")
    monkeypatch.setattr("recycle.recycle_bin_disabled", lambda _guid="": False)
    monkeypatch.setattr("recycle.contained_in_root", lambda *_args, **_kwargs: True)

    def fail_operation(_path):
        raise RecycleError(RECYCLE_UNAVAILABLE)

    monkeypatch.setattr("recycle._ifile_operation_recycle", fail_operation)
    with pytest.raises(RecycleError):
        recycle_file(target, root)
    assert target.exists()


def _unix_to_filetime(stamp: float) -> int:
    return int((stamp + 11_644_473_600) * 10_000_000)


def _i_v1(path: str, deleted: int) -> bytes:
    raw = path.encode("utf-16le") + b"\x00\x00"
    raw = raw.ljust(520, b"\x00")
    return (1).to_bytes(8, "little") + (12).to_bytes(8, "little") + deleted.to_bytes(8, "little") + raw


def _i_v2(path: str, deleted: int) -> bytes:
    encoded = path.encode("utf-16le") + b"\x00\x00"
    chars = len(encoded) // 2
    return (
        (2).to_bytes(8, "little")
        + (12).to_bytes(8, "little")
        + deleted.to_bytes(8, "little")
        + chars.to_bytes(4, "little")
        + encoded
    )


def test_i_file_v1_and_v2_path_and_timestamp(tmp_path):
    stamp = 1_700_000_000.0
    deleted = _unix_to_filetime(stamp)
    original = r"C:\Media\Complete\Adele - 21\Rolling.flac"
    v1 = tmp_path / "$IAAAAAA.flac"
    v2 = tmp_path / "$IBBBBBB.flac"
    v1.write_bytes(_i_v1(original, deleted))
    v2.write_bytes(_i_v2(original, deleted))
    assert _read_i_original_path(v1) == original
    assert _read_i_original_path(v2) == original
    path, filetime = _read_i_record(v2)
    assert path == original
    assert abs(filetime_to_unix(filetime) - stamp) < 1
    path, filetime = _read_i_record(v1)
    assert path == original
    assert abs(filetime_to_unix(filetime) - stamp) < 1


def test_stale_i_entry_does_not_match_when_now_is_checked(tmp_path):
    from recycle import _i_matches

    original = r"C:\Media\Complete\Adele - 21\Rolling.flac"
    stale = tmp_path / "$ISTALE.flac"
    stale.write_bytes(_i_v2(original, _unix_to_filetime(1_700_000_000.0)))
    assert _i_matches(stale, original.replace("/", "\\").casefold(), now=1_700_000_000.0)
    assert not _i_matches(stale, original.replace("/", "\\").casefold(), now=1_700_000_000.0 + 3600)

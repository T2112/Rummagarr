"""Rummagarr 1.21.1: silent upgrade, firewall task, and update-check logging."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

from changelog_notes import changelog_section
from tests.conftest import make_worker
from updater import installer_launch_args
from worker import settle_incomplete_downloads, stop_download

ROOT = Path(__file__).resolve().parents[1]


def test_version_and_changelog_cover_the_silent_upgrade():
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.21.3"
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    section = changelog_section(changelog, "1.21.1")
    assert "## [1.21.1] — 2026-12-08" in section
    assert "exit code 1" in section
    assert "Could not abort" in section
    assert "CloseApplications=force" in section
    assert "/FORCECLOSEAPPLICATIONS" in section
    assert "message box" in section
    assert "up to date" in section
    assert "update available" in section
    assert "check failed" in section
    assert "SHA-256 check is unchanged" in section
    assert "%LOCALAPPDATA%\\Programs\\Lidarr Soulseek" in section
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "**Version 1.21.3.**" in readme
    assert "/VERYSILENT" in readme
    assert "/FORCECLOSEAPPLICATIONS" in readme
    assert "/NORESTARTAPPLICATIONS" in readme
    assert "/MERGETASKS=!firewall" in readme
    assert "/MERGETASKS=firewall" in readme
    assert "does not show a message box" in readme


def test_installer_does_not_cancel_a_silent_upgrade_while_the_app_is_open():
    installer = (ROOT / "packaging" / "Rummagarr.iss").read_text(encoding="utf-8")
    assert "CloseApplications=force" in installer
    assert "RestartApplications=no" in installer
    assert "UsePreviousAppDir=yes" in installer
    assert "AppMutex={code:GetAppMutex}" in installer
    assert "Result := 'LidarrSoulseekMutex'" in installer
    assert "AppId={{7C3E9A2B-5F14-4D8E-9A6C-2B1F0E4D8A77}" in installer
    assert "DefaultDirName={localappdata}\\Programs\\Rummagarr" in installer
    assert "skipifnotsilent" in installer
    silent = installer.split("silent-firewall", 1)[1].split("Exit;", 1)[0]
    assert "MsgBox" not in silent
    assert "WizardIsTaskSelected('firewall')" in installer
    args = installer_launch_args(Path("Rummagarr-Setup-1.21.1.exe"))
    for flag in (
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/SP-",
        "/CLOSEAPPLICATIONS",
        "/FORCECLOSEAPPLICATIONS",
        "/NORESTARTAPPLICATIONS",
    ):
        assert flag in args


def test_firewall_script_updates_a_rule_without_deleting_it_first():
    script = (ROOT / "open-firewall.ps1").read_text(encoding="utf-8")
    assert "set rule" in script
    assert "add rule" in script
    assert "delete rule" not in script
    assert "Left firewall rule" in script
    assert "Write-Error" not in script
    assert "exit $script:updateFailed" in script
    from bridge_net import firewall_powershell

    generated = firewall_powershell(8788, r"C:\Program Files\Rummagarr.exe")
    assert "set rule" in generated
    assert "delete rule" not in generated
    assert "Left firewall rule" in generated
    assert "localport=8788" in generated
    assert "program=" in generated


def test_update_stop_does_not_log_could_not_abort(tmp_path, caplog):
    class InvalidStateError(Exception):
        pass

    class Manager:
        def __init__(self, exc: BaseException) -> None:
            self.exc = exc

        def abort(self, transfer) -> None:
            raise self.exc

    class Client:
        def __init__(self, exc: BaseException) -> None:
            self.transfers = Manager(exc)

    path = tmp_path / "song.flac"
    path.write_bytes(b"partial")
    transfer = SimpleNamespace(state="DOWNLOADING", filename="song.flac", local_path=str(path))
    caplog.set_level(logging.DEBUG)
    asyncio.run(stop_download(Client(InvalidStateError("DOWNLOADING")), transfer, for_update=True))
    asyncio.run(stop_download(Client(RuntimeError("closed")), transfer, for_update=True))
    assert "Could not abort" not in caplog.text
    assert "Stopped" in caplog.text
    assert path.is_file()

    caplog.clear()
    asyncio.run(stop_download(Client(InvalidStateError("done")), transfer, for_update=False))
    assert "Could not abort" not in caplog.text

    caplog.clear()
    asyncio.run(stop_download(Client(RuntimeError("closed")), transfer, for_update=False))
    assert "Could not abort song.flac" in caplog.text


def test_incomplete_files_are_cleaned_or_left_on_purpose(tmp_path, caplog):
    worker = make_worker(tmp_path)
    try:
        partial = worker.cfg.download_dir / "partial.flac"
        done = worker.cfg.download_dir / "done.flac"
        partial.write_bytes(b"partial")
        done.write_bytes(b"done")
        active = SimpleNamespace(state="DOWNLOADING", filename="partial.flac", local_path=str(partial))
        finished = SimpleNamespace(state="COMPLETE", filename="done.flac", local_path=str(done))
        worker.active_transfers = [active, finished]
        worker.cfg.clean_incomplete_on_fail = True

        class InvalidStateError(Exception):
            pass

        class Manager:
            def abort(self, transfer) -> None:
                raise InvalidStateError("already stopping")

        class Client:
            transfers = Manager()

        worker.client = Client()
        worker._update_stop = True
        caplog.set_level(logging.INFO, logger="rummagarr")
        asyncio.run(worker._abandon_transfers([active, finished]))
        assert "Could not abort" not in caplog.text
        assert partial.is_file()
        assert done.is_file()
        worker.settle_update_downloads()
        assert not partial.is_file()
        assert done.is_file()
        assert "Cleaned incomplete file" in caplog.text

        partial.write_bytes(b"partial")
        caplog.clear()
        worker.cfg.clean_incomplete_on_fail = False
        worker._update_transfers = [active]
        worker.settle_update_downloads()
        assert partial.is_file()
        assert "so the download can resume" in caplog.text
    finally:
        worker.close()


def test_a_file_that_cannot_be_deleted_is_left_to_resume(tmp_path, monkeypatch, caplog):
    path = tmp_path / "locked.flac"
    path.write_bytes(b"partial")

    class State:
        name = "INCOMPLETE"

    transfer = SimpleNamespace(state=State(), filename="locked.flac", local_path=str(path))

    def locked(self, *args, **kwargs):
        raise OSError("sharing violation")

    monkeypatch.setattr(Path, "unlink", locked)
    caplog.set_level(logging.INFO, logger="rummagarr")
    removed, left = settle_incomplete_downloads([transfer], tmp_path, clean=True)
    assert (removed, left) == (0, 1)
    assert path.is_file()
    assert "so the download can resume" in caplog.text
    assert "Could not abort" not in caplog.text


def test_failed_update_then_a_finished_album_is_imported(tmp_path):
    from dataclasses import replace

    worker = make_worker(tmp_path)
    try:
        worker.stop_downloads_for_update(timeout=0.01)
        assert worker._update_stop is True
        worker.clear_update_stop()
        assert worker._update_stop is False
        assert worker._update_transfers == []
        outcome, _detail = asyncio.run(_finish_album(worker, tmp_path / "after-failed-update.mp3", 41))
        assert outcome == "ok"
        assert worker.store.get(41)["status"] == "staged"
        assert any(name.casefold() == "ella" for name in worker._import_artists)
        assert (worker.cfg.complete_dir / "Ella - Hungover" / "after-failed-update.mp3").is_file()
    finally:
        worker.close()


def test_a_finished_album_still_imports_after_stop(tmp_path):
    worker = make_worker(tmp_path)
    try:
        outcome, detail = asyncio.run(_finish_album(worker, tmp_path / "stopped-complete.mp3", 42, stop_during_download=True))
        assert outcome == "ok"
        assert detail != "stop"
        assert worker.control.is_stopped()
        assert worker.store.get(42)["status"] == "staged"
        assert any(name.casefold() == "ella" for name in worker._import_artists)
    finally:
        worker.close()


def test_an_incomplete_album_still_halts_on_stop(tmp_path):
    worker = make_worker(tmp_path)
    try:
        outcome, detail = asyncio.run(
            _finish_album(worker, tmp_path / "stopped-partial.mp3", 43, stop_during_download=True, state="FAILED")
        )
        assert outcome == "halt"
        assert detail == "stop"
        assert worker.store.get(43)["status"] == "stopped"
        assert worker._import_artists == []
    finally:
        worker.close()


def _finish_album(worker, source: Path, album_id: int, *, stop_during_download: bool = False, state: str = "COMPLETE"):
    from dataclasses import replace

    source.write_bytes(b"audio-bytes")
    transfer = SimpleNamespace(state=state, filename=source.name, local_path=str(source), username="peer")

    class Client:
        def __init__(self) -> None:
            self.transfers = self

        async def download(self, username: str, filename: str):
            if stop_during_download:
                worker.control.stop()
            return transfer

    worker.client = Client()
    worker.cfg = replace(worker.cfg, smarter_queue=False, download_timeout_minutes=5, convert_to_mp3=False)
    worker.maybe_auto_import = lambda **_kwargs: None
    worker.control.start()

    class Best:
        username = "peer"
        remote_dir = "music"
        score = 10
        files = [SimpleNamespace(filename=source.name)]

    return worker._download_one(Best(), {"title": "Hungover"}, "k", album_id, "Ella", "Hungover", None, [])


def test_helper_script_takes_parameters_and_uses_a_bom(tmp_path, monkeypatch):
    import subprocess

    from updater import (
        append_helper_log,
        cleanup_update_files,
        ensure_helper_stays_up,
        update_helper_command,
        update_helper_script,
        write_update_helper,
    )

    script = update_helper_script()
    curly = "C:\\Users\\Zo\u00eb\\Rummagarr\u2019s Setup.exe"
    assert "param(" in script
    assert "$ProcessId" in script
    assert "$InstallerPath" in script
    assert "$ExpectedSha256" in script
    assert "Get-FileHash" in script
    assert script.index("PathType Leaf") < script.index("Get-FileHash")
    assert script.index("The installer path is a folder, not a file") < script.index("Get-FileHash")
    assert "The installer file is missing, so it was not started" in script
    assert "The installer could not be hashed, so it was not started" in script
    assert "app still running after 60s, continuing" in script
    assert script.index("app still running after 60s, continuing") < script.index("Get-FileHash")
    assert "The installer checksum is missing, so it was not started" in script
    assert "Mandatory = $true)][string]$ExpectedSha256" not in script
    assert "You cannot call a method on a null-valued expression" not in script
    assert script.index("Get-FileHash") < script.index("-PassThru")
    assert "$null = $proc.Handle" in script
    assert "WaitForExit" in script
    assert script.index("$null = $proc.Handle") < script.index("WaitForExit")
    assert script.index("WaitForExit") < script.index("$proc.ExitCode")
    assert "-PassThru" in script
    assert "-Wait -PassThru" not in script
    assert "$code = 1" not in script
    assert "update-helper.log" in script
    assert "Start-Process -FilePath $AppPath" in script
    assert curly not in script
    assert "4321" not in script
    path = write_update_helper(tmp_path / "rummagarr-update-launch.ps1")
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    assert "Zo\u00eb" not in text
    digest = "ab" * 32
    command = update_helper_command(
        path,
        pid=99,
        installer=Path(curly),
        expected_sha256=digest.upper(),
        app_path=curly,
    )
    assert command[command.index("-ProcessId") + 1] == "99"
    assert command[command.index("-InstallerPath") + 1] == curly
    assert command[command.index("-ExpectedSha256") + 1] == digest
    assert command[command.index("-AppPath") + 1] == curly
    assert curly not in text

    log_path = tmp_path / "Rummagarr" / "update-helper.log"
    monkeypatch.setattr("updater.helper_log_path", lambda: log_path)

    class Exited:
        def wait(self, timeout=0):
            return 3

    try:
        ensure_helper_stays_up(Exited())
    except OSError as exc:
        assert "code 3" in str(exc)
    else:
        raise AssertionError("a helper that exits immediately must be reported")
    assert "code 3" in log_path.read_text(encoding="utf-8")
    append_helper_log("second line")

    class Alive:
        def wait(self, timeout=0):
            raise subprocess.TimeoutExpired(cmd="powershell", timeout=timeout)

    ensure_helper_stays_up(Alive())

    import os
    import time

    folder = tmp_path / "rummagarr-update-abc"
    folder.mkdir()
    (folder / "Rummagarr-Setup-1.21.1.exe").write_bytes(b"setup")
    (folder / "rummagarr-update-launch.ps1").write_text("helper", encoding="utf-8")
    (tmp_path / "keep.txt").write_text("keep", encoding="utf-8")
    fresh = tmp_path / "rummagarr-update-fresh"
    fresh.mkdir()
    (fresh / "setup.exe").write_bytes(b"new")
    assert cleanup_update_files(tmp_path) == 0
    assert folder.is_dir()
    assert fresh.is_dir()
    old = time.time() - (2 * 60 * 60)
    os.utime(folder, (old, old))
    for child in folder.iterdir():
        os.utime(child, (old, old))
    monkeypatch.setattr("updater._folder_in_use", lambda path: path == folder)
    assert cleanup_update_files(tmp_path) == 0
    assert folder.is_dir()
    monkeypatch.setattr("updater._folder_in_use", lambda path: False)
    assert cleanup_update_files(tmp_path) == 1
    assert not folder.exists()
    assert fresh.is_dir()
    assert (tmp_path / "keep.txt").is_file()

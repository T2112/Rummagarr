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
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.21.1"
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    section = changelog_section(changelog, "1.21.1")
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
    assert "**Version 1.21.1.**" in readme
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

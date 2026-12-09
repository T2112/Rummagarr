"""Rummagarr 1.21.2: exit during a share scan, and a clear helper path error."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

from changelog_notes import changelog_section
from tests.conftest import make_worker
from updater import update_helper_script
from worker import daemon_share_executor, release_share_executor

ROOT = Path(__file__).resolve().parents[1]


def test_version_and_changelog_describe_the_prompt_exit():
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.21.2"
    section = changelog_section((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), "1.21.2")
    assert "executor.shutdown" in section
    assert "60 second" in section
    assert "daemon" in section
    assert "folder, not a file" in section or "a folder" in section
    assert "null-valued expression" in section
    assert "SHA-256 check is otherwise unchanged" in section
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "**Version 1.21.2.**" in readme
    assert "Version 1.21.2 closes promptly" in readme


def test_helper_rejects_a_folder_before_hashing():
    script = update_helper_script()
    folder = script.index("The installer path is a folder, not a file")
    missing = script.index("The installer file is missing, so it was not started")
    hashed = script.index("Get-FileHash")
    assert folder < hashed
    assert missing < hashed
    assert "The installer could not be hashed, so it was not started" in script
    assert "PathType Leaf" in script
    assert "PathType Container" in script


def test_share_scan_threads_are_daemons_and_shutdown_does_not_wait():
    started = threading.Event()
    release = threading.Event()

    def slow() -> None:
        started.set()
        release.wait(30)

    pool = daemon_share_executor()
    try:
        pool.submit(slow)
        assert started.wait(2)
        assert pool._threads
        assert all(thread.daemon for thread in pool._threads)
        began = time.monotonic()
        pool.shutdown(wait=False, cancel_futures=True)
        assert time.monotonic() - began < 1
    finally:
        release.set()


def test_stop_soulseek_does_not_wait_for_the_share_scan(tmp_path):
    worker = make_worker(tmp_path)
    calls = []

    class Executor:
        def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
            calls.append(wait)
            if wait:
                time.sleep(30)

    class Shares:
        executor = Executor()

    class Client:
        def __init__(self) -> None:
            self.shares = Shares()

        async def stop(self) -> None:
            if self.shares.executor is not None:
                self.shares.executor.shutdown(wait=True)

    async def run() -> float:
        worker.client = Client()
        worker._share_task = asyncio.create_task(asyncio.sleep(30), name="share-scan")
        began = time.monotonic()
        await worker.stop_soulseek()
        return time.monotonic() - began

    try:
        elapsed = asyncio.run(run())
        assert elapsed < 5
        assert True not in calls
        assert worker.client is None
        assert worker._share_task is None
    finally:
        worker.close()


def test_release_share_executor_shuts_down_without_waiting():
    seen = {}

    class Executor:
        def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
            seen["wait"] = wait
            seen["cancel"] = cancel_futures

    class Shares:
        executor = Executor()

    class Client:
        shares = Shares()

    client = Client()
    release_share_executor(client)
    assert client.shares.executor is None
    assert seen == {"wait": False, "cancel": True}

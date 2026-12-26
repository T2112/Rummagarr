"""Rummagarr 1.21.2 and 1.21.3: exit during a share scan, and a clear helper path error."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from changelog_notes import changelog_section
from process_launch import popen_hidden
from tests.conftest import make_worker
from updater import update_helper_script
from worker import ShareScanExecutor, release_share_executor, share_scan_executor

ROOT = Path(__file__).resolve().parents[1]


def test_version_and_changelog_describe_the_prompt_exit():
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.21.3"
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    previous = changelog_section(text, "1.21.2")
    assert "executor.shutdown" in previous
    section = changelog_section(text, "1.21.3")
    assert "does not join" in section
    assert "60 second" in section
    assert "app still running after 60s, continuing" in section
    assert "<1.8" in section
    assert "executor_factory" in section
    assert "checksum is missing" in section or "installer checksum" in section
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "**Version 1.21.3.**" in readme
    assert "Version 1.21.3 closes even when a share scan" in readme
    source = (ROOT / "worker.py").read_text(encoding="utf-8")
    assert "_threads_queues" not in source
    assert "from concurrent.futures.thread import" not in source
    assert "executor_factory=share_scan_executor" in source
    assert "aioslsk>=1.6.3,<1.8" in (ROOT / "requirements.txt").read_text(encoding="utf-8")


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


def test_submit_during_shutdown_does_not_leave_the_future_pending():
    """Shutdown landing between the stop check and the queue put must not stick.

    The put is held until shutdown has been asked to run. If the job is queued
    after the lock is released, shutdown can wake the worker and leave first,
    and the Future never finishes.
    """
    pool = ShareScanExecutor(max_workers=1)
    started = threading.Event()
    release = threading.Event()
    pool.submit(lambda: started.set() or release.wait(5))
    assert started.wait(2)

    entered = threading.Event()
    go = threading.Event()
    real_put = pool._queue.put

    def put(item, *args, **kwargs):
        if item is not None and not entered.is_set():
            entered.set()
            go.wait(2)
        real_put(item, *args, **kwargs)

    pool._queue.put = put
    box: dict = {}

    def do_submit() -> None:
        box["future"] = pool.submit(lambda: "done")

    thread = threading.Thread(target=do_submit)
    stopper = threading.Thread(target=lambda: pool.shutdown(wait=False, cancel_futures=True))
    thread.start()
    assert entered.wait(2)
    stopper.start()
    time.sleep(0.05)
    go.set()
    thread.join(3)
    stopper.join(3)
    future = box["future"]
    deadline = time.monotonic() + 2
    while not future.done() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert future.done()
    release.set()


@pytest.mark.filterwarnings("ignore:Exception in thread:pytest.PytestUnhandledThreadExceptionWarning")
def test_system_exit_in_a_scan_is_not_stored_on_the_future():
    pool = ShareScanExecutor(max_workers=1)
    future = pool.submit(lambda: (_ for _ in ()).throw(SystemExit(3)))
    deadline = time.monotonic() + 2
    while any(thread.is_alive() for thread in pool._threads) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not future.done()
    assert not any(thread.is_alive() for thread in pool._threads)
    pool.shutdown(wait=False, cancel_futures=True)


def test_share_scan_shutdown_returns_while_a_job_is_running():
    started = threading.Event()
    release = threading.Event()

    def slow() -> None:
        started.set()
        release.wait(30)

    pool = share_scan_executor()
    try:
        pool.submit(slow)
        assert started.wait(2)
        assert pool._threads
        assert all(thread.daemon for thread in pool._threads)
        began = time.monotonic()
        pool.shutdown(wait=True)
        assert time.monotonic() - began < 1
    finally:
        release.set()


def test_interpreter_exit_does_not_wait_for_a_share_scan():
    """A scan already running must not be joined when the process ends.

    CPython joins ThreadPoolExecutor workers at interpreter shutdown even after
    shutdown(wait=False). This runs the real pool in a child process.
    """
    code = """
import time
from worker import share_scan_executor
pool = share_scan_executor()
pool.submit(lambda: time.sleep(8))
time.sleep(0.3)
pool.shutdown(wait=False, cancel_futures=True)
"""
    began = time.monotonic()
    proc = popen_hidden([sys.executable, "-c", code], cwd=ROOT)
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        raise AssertionError(f"interpreter exit waited for the share scan ({time.monotonic() - began:.1f}s)")
    assert proc.returncode == 0
    assert time.monotonic() - began < 3


def test_stop_soulseek_does_not_wait_for_the_share_scan(tmp_path):
    worker = make_worker(tmp_path)
    pool = share_scan_executor()
    release = threading.Event()
    pool.submit(lambda: release.wait(8))
    assert pool._threads
    time.sleep(0.2)

    class Client:
        def __init__(self) -> None:
            self.shares = type("Shares", (), {"executor": pool})()

        async def stop(self) -> None:
            # aioslsk SharesManager.stop calls shutdown() and waits by default.
            if self.shares.executor is not None:
                self.shares.executor.shutdown()

    async def run() -> float:
        worker.client = Client()
        worker._share_task = asyncio.create_task(asyncio.sleep(30), name="share-scan")
        began = time.monotonic()
        await worker.stop_soulseek()
        return time.monotonic() - began

    try:
        elapsed = asyncio.run(run())
        assert elapsed < 3
        assert worker.client is None
        assert worker._share_task is None
    finally:
        release.set()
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
    kept = client.shares.executor
    release_share_executor(client)
    assert client.shares.executor is kept
    assert seen == {"wait": False, "cancel": True}

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

import httpx

from control import WorkerControl
from state import JobStore

from updater import (
    RELEASES_PAGE_URL,
    UPDATE_BLOCKED_MESSAGE,
    UpdateError,
    UpdateStatus,
    check_for_update,
    download_verified,
    installer_after_exit_script,
    installer_launch_args,
    log_update_decision,
    is_github_download_url,
    is_newer,
    load_skipped_update,
    parse_release,
    parse_sha256_text,
    parse_version,
    prompt_kind,
    recheck_installer,
    remember_skipped_update,
    verify_installer,
    wait_for_worker_stop,
)


def test_version_comparison_is_numeric():
    assert parse_version("v1.4.0") == parse_version("1.4.0")
    assert parse_version("1.4") == parse_version("1.4.0")
    assert parse_version("1.10.0") > parse_version("1.9.0")
    assert parse_version("1.4.0") > parse_version("1.3.0")
    assert parse_version("1.4.0-rc1") < parse_version("1.4.0")
    assert parse_version("1.4.0-rc2") > parse_version("1.4.0-rc1")
    assert parse_version("1.4.0-rc1") > parse_version("1.3.9")
    assert is_newer("1.10.0", "1.9.0")
    assert is_newer("v1.4.0", "1.3.0")
    assert not is_newer("1.4.0", "1.4.0")
    assert not is_newer("1.3.0", "v1.4.0")
    try:
        parse_version("not-a-version")
    except ValueError:
        pass
    else:
        raise AssertionError("words are not a version")


def _asset_url(tag: str, name: str) -> str:
    return f"https://github.com/T2112/Rummagarr/releases/download/{tag}/{name}"


def _payload(
    tag: str = "v1.5.0",
    *,
    with_installer: bool = True,
    with_checksum: bool = True,
    size: int = 11,
    notes: str = "Fixed a stall.",
) -> dict:
    name = f"LidarrSoulseek-Setup-{tag[1:]}.exe"
    assets = [
        {"name": "source.zip", "browser_download_url": "https://example.test/source.zip", "size": 4},
    ]
    if with_installer:
        assets.insert(
            0,
            {
                "name": name,
                "browser_download_url": _asset_url(tag, name),
                "size": size,
            },
        )
        if with_checksum:
            assets.append(
                {
                    "name": name + ".sha256",
                    "browser_download_url": _asset_url(tag, name + ".sha256"),
                    "size": 80,
                }
            )
    return {
        "tag_name": tag,
        "html_url": f"https://github.com/T2112/lidarr-soulseek/releases/tag/{tag}",
        "body": notes,
        "assets": assets,
    }


def test_rummagarr_installer_is_preferred_and_the_old_name_still_installs():
    from updater import installer_name_for

    assert installer_name_for("1.10.0") == "Rummagarr-Setup-1.10.0.exe"
    assert is_newer("1.10.0", "1.9.4")
    both = _payload()
    both["assets"].insert(
        0,
        {
            "name": "Rummagarr-Setup-1.5.0.exe",
            "browser_download_url": _asset_url("v1.5.0", "Rummagarr-Setup-1.5.0.exe"),
            "size": 11,
        },
    )
    both["assets"].append(
        {
            "name": "Rummagarr-Setup-1.5.0.exe.sha256",
            "browser_download_url": _asset_url("v1.5.0", "Rummagarr-Setup-1.5.0.exe.sha256"),
            "size": 80,
        }
    )
    status = parse_release(both, current="1.4.0", skipped=None, installed=True, platform="nt")
    assert status.asset_name == "Rummagarr-Setup-1.5.0.exe"
    assert status.can_install
    assert status.checksum_url.endswith("Rummagarr-Setup-1.5.0.exe.sha256")
    legacy = parse_release(_payload(), current="1.4.0", skipped=None, installed=True, platform="nt")
    assert legacy.newer
    assert legacy.asset_name == "LidarrSoulseek-Setup-1.5.0.exe"
    assert legacy.can_install


def test_release_parsing_finds_the_installer_and_checksum():
    status = parse_release(_payload(), current="1.4.0", skipped=None, installed=True, platform="nt")
    assert status.latest == "1.5.0"
    assert status.newer
    assert status.notes == "Fixed a stall."
    assert status.page_url.endswith("/v1.5.0")
    assert status.can_install
    assert status.asset_name == "LidarrSoulseek-Setup-1.5.0.exe"
    assert status.asset_size == 11
    assert status.checksum_url.endswith(".sha256")
    assert status.error is None

    same = parse_release(_payload("v1.4.0"), current="1.4.0", skipped=None, installed=True, platform="nt")
    assert not same.newer
    assert prompt_kind(same, manual=True) == "current"
    assert prompt_kind(same, manual=False) == "quiet"

    source = parse_release(_payload(), current="1.4.0", skipped=None, installed=False)
    assert source.newer
    assert not source.can_install
    assert source.error is None
    assert prompt_kind(source, manual=False) == "prompt"

    missing = parse_release(_payload(with_installer=False), current="1.4.0", skipped=None, installed=True, platform="nt")
    assert missing.newer
    assert not missing.can_install
    assert "Rummagarr-Setup-1.5.0.exe" in (missing.error or "")
    assert "LidarrSoulseek-Setup-1.5.0.exe" in (missing.error or "")


def test_skip_version_is_remembered_until_a_newer_release(tmp_path):
    store = JobStore(tmp_path / "state.sqlite3")
    try:
        remember_skipped_update(store, "v1.5.0")
        assert load_skipped_update(store) == "1.5.0"
        skipped = load_skipped_update(store)
        held = parse_release(_payload("v1.5.0"), current="1.4.0", skipped=skipped, installed=False)
        assert held.newer and held.skipped
        assert prompt_kind(held, manual=False) == "quiet"
        assert prompt_kind(held, manual=True) == "prompt"
        newer = parse_release(_payload("v1.6.0"), current="1.4.0", skipped=skipped, installed=False)
        assert newer.newer and not newer.skipped
        assert prompt_kind(newer, manual=False) == "prompt"
        junk = parse_release(_payload("v1.5.0"), current="1.4.0", skipped="nope", installed=False)
        assert junk.newer and not junk.skipped
    finally:
        store.close()


def test_update_check_uses_the_rummagarr_release():
    from updater import RELEASE_API_URLS

    assert RELEASE_API_URLS == ("https://api.github.com/repos/T2112/Rummagarr/releases/latest",)
    seen = []

    def published(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=_payload("v1.6.0"))

    with httpx.Client(transport=httpx.MockTransport(published)) as client:
        status = check_for_update("1.4.0", client=client)
    assert seen == ["https://api.github.com/repos/T2112/Rummagarr/releases/latest"]
    assert status.latest == "1.6.0"
    assert status.error is None

    def missing(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(404, json={"message": "Not Found"})

    seen.clear()
    with httpx.Client(transport=httpx.MockTransport(missing)) as client:
        status = check_for_update("1.4.0", client=client)
    assert seen == ["https://api.github.com/repos/T2112/Rummagarr/releases/latest"]
    assert "lidarr-soulseek" not in "".join(seen)
    assert "No GitHub release" in (status.error or "")

    def limited(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(403, json={"message": "API rate limit exceeded"})

    seen.clear()
    with httpx.Client(transport=httpx.MockTransport(limited)) as client:
        status = check_for_update("1.4.0", client=client)
    assert len(seen) == 1
    assert "T2112/Rummagarr" in seen[0]
    assert status.error == "GitHub rate limit reached. Try again in a little while."


def test_update_client_follows_a_renamed_repository_redirect(monkeypatch):
    """A 301 from T2112/Rummagarr is followed. The previous repository name is not requested.

    Confirmed against api.github.com on 2026-10-27: GET
    /repos/github/gh-cli/releases/latest returned 301 to
    /repositories/212613049/releases/latest, and httpx with
    follow_redirects=True read the release JSON (tag v2.103.3).
    """
    import updater

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if "/T2112/Rummagarr/releases/latest" in url:
            return httpx.Response(
                301,
                headers={"Location": "https://api.github.com/repositories/1/releases/latest"},
            )
        body = _payload("v1.19.2")
        body["assets"].insert(
            0,
            {
                "name": "Rummagarr-Setup-1.19.2.exe",
                "browser_download_url": _asset_url("v1.19.2", "Rummagarr-Setup-1.19.2.exe"),
                "size": 11,
            },
        )
        return httpx.Response(200, json=body)

    real_client = httpx.Client

    def factory(*args, **kwargs):
        assert kwargs.get("follow_redirects") is False
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(updater.httpx, "Client", factory)
    status = check_for_update("1.19.1", installed=True, platform="nt")
    assert status.error is None
    assert status.latest == "1.19.2"
    assert status.asset_name == "Rummagarr-Setup-1.19.2.exe"
    assert any("/T2112/Rummagarr/" in url for url in seen)
    assert not any("lidarr-soulseek" in url for url in seen)
    assert any(url.endswith("/repositories/1/releases/latest") for url in seen)


def test_release_redirect_off_api_github_is_refused():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "api.github.com":
            return httpx.Response(301, headers={"Location": "https://example.test/releases/latest"})
        return httpx.Response(200, json=_payload("v9.9.9"))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        status = check_for_update(
            "1.4.0",
            client=client,
            url="https://api.github.com/repos/T2112/Rummagarr/releases/latest",
        )
    assert "api.github.com" in (status.error or "")
    assert status.latest is None
    assert not any("example.test" in url for url in seen)


def test_check_reports_rate_limit_and_network_errors():
    def rate_limit(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "API rate limit exceeded for 203.0.113.4."})

    with httpx.Client(transport=httpx.MockTransport(rate_limit)) as client:
        status = check_for_update("1.4.0", client=client, url="https://example.test/latest")
    assert status.error == "GitHub rate limit reached. Try again in a little while."
    assert prompt_kind(status, manual=True) == "error"
    assert prompt_kind(status, manual=False) == "quiet"

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    with httpx.Client(transport=httpx.MockTransport(offline)) as client:
        status = check_for_update("1.4.0", client=client, url="https://example.test/latest")
    assert status.error == "Could not reach GitHub to check for updates."

    def missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    with httpx.Client(transport=httpx.MockTransport(missing)) as client:
        status = check_for_update("1.4.0", client=client, url="https://example.test/latest")
    assert "No GitHub release" in (status.error or "")


def test_download_checks_size_and_sha256(tmp_path, caplog):
    body = b"installer-bytes"
    digest = hashlib.sha256(body).hexdigest()
    name = "LidarrSoulseek-Setup-1.5.0.exe"
    status = parse_release(
        _payload(size=len(body)),
        current="1.4.0",
        skipped=None,
        installed=True,
        platform="nt",
    )

    def ok(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".sha256"):
            return httpx.Response(200, text=f"{digest}  {name}\n")
        return httpx.Response(200, content=body)

    dest = tmp_path / name
    with httpx.Client(transport=httpx.MockTransport(ok)) as client:
        saved = download_verified(status, dest, client=client)
    assert saved.path.read_bytes() == body
    assert saved.sha256 == digest
    assert parse_sha256_text(f"sha256:{digest}") == digest

    def bad_hash(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".sha256"):
            return httpx.Response(200, text=("a" * 64) + f"  {name}\n")
        return httpx.Response(200, content=body)

    caplog.set_level("ERROR", logger="rummagarr.updater")
    wrong = tmp_path / "wrong.exe"
    wrong.write_bytes(b"previous-installer")
    with httpx.Client(transport=httpx.MockTransport(bad_hash)) as client:
        try:
            download_verified(status, wrong, client=client)
        except UpdateError as exc:
            assert exc.blocked
            assert str(exc) == UPDATE_BLOCKED_MESSAGE
            assert RELEASES_PAGE_URL in str(exc)
        else:
            raise AssertionError("bad checksum should fail")
    assert wrong.read_bytes() == b"previous-installer"
    assert not wrong.with_name(wrong.name + ".part").exists()
    assert any("does not match" in record.message for record in caplog.records)
    assert any("Deleted unverified download" in record.message for record in caplog.records)

    short = parse_release(_payload(size=99), current="1.4.0", skipped=None, installed=True, platform="nt")
    short_dest = tmp_path / "short.exe"
    with httpx.Client(transport=httpx.MockTransport(ok)) as client:
        try:
            download_verified(short, short_dest, client=client)
        except UpdateError as exc:
            assert "99" in str(exc)
        else:
            raise AssertionError("size mismatch should fail")
    assert not short_dest.exists()
    assert not short_dest.with_name(short_dest.name + ".part").exists()


def test_verify_installer_accepts_a_matching_file(tmp_path):
    path = tmp_path / "setup.exe"
    path.write_bytes(b"abc")
    digest = hashlib.sha256(b"abc").hexdigest()
    verify_installer(path, 3, digest)
    verify_installer(path, 3, digest.upper())
    try:
        verify_installer(path, 4, digest)
    except UpdateError as exc:
        assert "4" in str(exc)
    else:
        raise AssertionError("wrong size should fail")
    for missing in (None, "", "abc", "g" * 64):
        try:
            verify_installer(path, 3, missing)
        except UpdateError as exc:
            assert not exc.blocked
            assert "checksum" in str(exc).lower()
        else:
            raise AssertionError("missing or malformed checksum should fail")


def _installed(payload: dict):
    return parse_release(payload, current="1.4.0", skipped=None, installed=True, platform="nt")


def _assert_blocked(exc: UpdateError) -> None:
    assert exc.blocked
    assert str(exc) == UPDATE_BLOCKED_MESSAGE
    assert "could not be verified" in str(exc)
    assert RELEASES_PAGE_URL in str(exc)


def test_missing_checksum_stops_and_removes_a_partial_download(tmp_path, caplog):
    caplog.set_level("ERROR", logger="rummagarr.updater")
    status = _installed(_payload(with_checksum=False, size=4))
    assert status.can_install
    assert status.checksum_url is None
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=b"should-not-download")

    dest = tmp_path / "Rummagarr-Setup-1.5.0.exe"
    partial = dest.with_name(dest.name + ".part")
    partial.write_bytes(b"stale-unverified")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        try:
            download_verified(status, dest, client=client)
        except UpdateError as exc:
            _assert_blocked(exc)
        else:
            raise AssertionError("missing checksum should stop")
    assert seen == []
    assert not dest.exists()
    assert not partial.exists()
    assert any("no checksum" in record.message for record in caplog.records)
    assert any("Deleted unverified download" in record.message for record in caplog.records)


def test_malformed_checksum_stops_and_removes_the_download(tmp_path, caplog):
    caplog.set_level("ERROR", logger="rummagarr.updater")
    body = b"installer-bytes"
    status = _installed(_payload(size=len(body)))
    for bad in ("", "not-a-digest\n", "sha256:abcd\n"):
        try:
            parse_sha256_text(bad)
        except UpdateError as exc:
            assert "SHA-256" in str(exc)
        else:
            raise AssertionError("malformed checksum text should fail")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".sha256"):
            return httpx.Response(200, text="not-a-digest\n")
        return httpx.Response(200, content=body)

    dest = tmp_path / (status.asset_name or "setup.exe")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        try:
            download_verified(status, dest, client=client)
        except UpdateError as exc:
            _assert_blocked(exc)
        else:
            raise AssertionError("malformed checksum should stop")
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()
    assert any("not a SHA-256" in record.message for record in caplog.records)
    assert any("Deleted unverified download" in record.message for record in caplog.records)


def test_checksum_fetch_failure_stops_and_removes_the_download(tmp_path, caplog):
    caplog.set_level("ERROR", logger="rummagarr.updater")
    body = b"installer-bytes"
    status = _installed(_payload(size=len(body)))

    def offline(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".sha256"):
            raise httpx.ConnectError("offline")
        return httpx.Response(200, content=body)

    dest = tmp_path / (status.asset_name or "setup.exe")
    with httpx.Client(transport=httpx.MockTransport(offline)) as client:
        try:
            download_verified(status, dest, client=client)
        except UpdateError as exc:
            _assert_blocked(exc)
        else:
            raise AssertionError("checksum fetch failure should stop")
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()
    assert any("Could not fetch the release checksum" in record.message for record in caplog.records)

    caplog.clear()

    def http_error(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".sha256"):
            return httpx.Response(500, text="unavailable")
        return httpx.Response(200, content=body)

    other = tmp_path / "other.exe"
    with httpx.Client(transport=httpx.MockTransport(http_error)) as client:
        try:
            download_verified(status, other, client=client)
        except UpdateError as exc:
            _assert_blocked(exc)
        else:
            raise AssertionError("checksum HTTP failure should stop")
    assert not other.exists()
    assert not other.with_name(other.name + ".part").exists()
    assert any("HTTP 500" in record.message for record in caplog.records)


def test_release_workflow_publishes_a_checksum_for_every_installer():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "windows-installer.yml").read_text(
        encoding="utf-8"
    )
    assert 'sha256sum "Rummagarr-Setup-${version}.exe" > "Rummagarr-Setup-${version}.exe.sha256"' in workflow
    assert 'sha256sum -c "Rummagarr-Setup-${version}.exe.sha256"' not in workflow
    assert '"${asset}.sha256"' in workflow
    assert "Refusing to publish" in workflow
    assert "gh release download" in workflow
    assert "does not match its checksum" in workflow
    assert "--draft" in workflow
    assert "--draft=false" in workflow
    assert "isDraft" in workflow
    assert "already published" in workflow
    assert "try ${attempt} of 5" in workflow
    assert workflow.index("isDraft") < workflow.index('gh release edit "$tag" --draft')
    assert workflow.index("gh release download") < workflow.index("--draft=false")


def test_checksum_accepts_crlf_uppercase_and_extra_lines(tmp_path):
    body = b"installer-bytes"
    digest = hashlib.sha256(body).hexdigest()
    text = "\r\n" + digest.upper() + "  setup.exe\r\n" + ("b" * 64) + "  other.exe\r\n"
    assert parse_sha256_text(text) == digest
    assert parse_sha256_text(digest.upper() + "\r\n") == digest
    status = _installed(_payload(size=len(body)))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".sha256"):
            return httpx.Response(200, text=text)
        return httpx.Response(200, content=body)

    dest = tmp_path / "crlf.exe"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        saved = download_verified(status, dest, client=client)
    assert saved.sha256 == digest
    assert saved.path.read_bytes() == body


def test_timeout_and_unexpected_errors_delete_the_partial(tmp_path):
    body = b"installer-bytes"
    status = _installed(_payload(size=len(body)))

    def timeout(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".sha256"):
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, content=body)

    dest = tmp_path / "timeout.exe"
    with httpx.Client(transport=httpx.MockTransport(timeout)) as client:
        try:
            download_verified(status, dest, client=client)
        except UpdateError as exc:
            _assert_blocked(exc)
        else:
            raise AssertionError("timeout should stop")
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()

    def boom(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".sha256"):
            raise RuntimeError("boom")
        return httpx.Response(200, content=body)

    other = tmp_path / "boom.exe"
    with httpx.Client(transport=httpx.MockTransport(boom)) as client:
        try:
            download_verified(status, other, client=client)
        except RuntimeError as exc:
            assert str(exc) == "boom"
        else:
            raise AssertionError("unexpected errors should propagate")
    assert not other.exists()
    assert not other.with_name(other.name + ".part").exists()


def test_non_github_download_urls_are_refused(tmp_path):
    assert is_github_download_url(_asset_url("v1.20.0", "Rummagarr-Setup-1.20.0.exe"))
    assert is_github_download_url("https://objects.githubusercontent.com/github-production-release-asset/1")
    assert is_github_download_url("https://release-assets.githubusercontent.com/github-production-release-asset/1?sp=r")
    assert not is_github_download_url("http://github.com/T2112/Rummagarr/releases/download/v1.20.0/a.exe")
    assert not is_github_download_url("https://example.test/a.exe")
    assert not is_github_download_url("https://github.com.evil.test/a.exe")
    assert not is_github_download_url("https://evil.github.com/a.exe")
    assert not is_github_download_url("https://user:pass@github.com/a.exe")

    foreign = _payload()
    foreign["assets"][0]["browser_download_url"] = "https://example.test/LidarrSoulseek-Setup-1.5.0.exe"
    parsed = parse_release(foreign, current="1.4.0", skipped=None, installed=True, platform="nt")
    assert not parsed.can_install
    assert parsed.asset_url is None
    assert "GitHub download" in (parsed.error or "")

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=b"nope")

    crafted = UpdateStatus(
        current="1.4.0",
        latest="1.5.0",
        newer=True,
        can_install=True,
        asset_name="Rummagarr-Setup-1.5.0.exe",
        asset_url="https://example.test/Rummagarr-Setup-1.5.0.exe",
        asset_size=4,
        checksum_url=_asset_url("v1.5.0", "Rummagarr-Setup-1.5.0.exe.sha256"),
    )
    dest = tmp_path / "foreign.exe"
    partial = dest.with_name(dest.name + ".part")
    partial.write_bytes(b"stale")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        try:
            download_verified(crafted, dest, client=client)
        except UpdateError as exc:
            _assert_blocked(exc)
        else:
            raise AssertionError("non-GitHub URL should be refused")
    assert seen == []
    assert not dest.exists()
    assert not partial.exists()


def test_asset_redirects_stay_on_github_hosts(tmp_path):
    body = b"installer-bytes"
    digest = hashlib.sha256(body).hexdigest()
    status = _installed(_payload(size=len(body)))
    seen: list[str] = []

    def allowed(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        host = request.url.host
        if host == "github.com" and request.url.path.endswith(".sha256"):
            return httpx.Response(302, headers={"Location": "https://objects.githubusercontent.com/checksum"})
        if host == "objects.githubusercontent.com":
            return httpx.Response(200, text=f"{digest}  setup.exe\n")
        if host == "github.com":
            return httpx.Response(
                302,
                headers={"Location": "https://release-assets.githubusercontent.com/installer?sp=r"},
            )
        if host == "release-assets.githubusercontent.com":
            return httpx.Response(200, content=body)
        raise AssertionError(host)

    dest = tmp_path / "redirect.exe"
    with httpx.Client(transport=httpx.MockTransport(allowed)) as client:
        saved = download_verified(status, dest, client=client)
    assert saved.path.read_bytes() == body
    assert "objects.githubusercontent.com" in seen
    assert "release-assets.githubusercontent.com" in seen

    def evil(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "github.com" and not request.url.path.endswith(".sha256"):
            return httpx.Response(302, headers={"Location": "https://example.test/evil.exe"})
        return httpx.Response(200, text=f"{digest}  setup.exe\n")

    seen.clear()
    bad = tmp_path / "evil.exe"
    with httpx.Client(transport=httpx.MockTransport(evil)) as client:
        try:
            download_verified(status, bad, client=client)
        except UpdateError as exc:
            _assert_blocked(exc)
        else:
            raise AssertionError("redirect off GitHub should stop")
    assert not any("example.test" in url for url in seen)
    assert not bad.exists()
    assert not bad.with_name(bad.name + ".part").exists()


def test_recheck_refuses_a_changed_installer_before_launch(tmp_path, monkeypatch):
    import updater

    body = b"installer-bytes"
    digest = hashlib.sha256(body).hexdigest()
    path = tmp_path / "setup.exe"
    path.write_bytes(body)
    launched = []
    monkeypatch.setattr(updater, "launch_installer", lambda installer: launched.append(installer))
    recheck_installer(path, digest)
    updater.launch_installer(path)
    assert launched == [path]
    path.write_bytes(b"tampered-after-the-wait")
    try:
        recheck_installer(path, digest)
        updater.launch_installer(path)
    except UpdateError as exc:
        _assert_blocked(exc)
    else:
        raise AssertionError("a changed installer must not launch")
    assert launched == [path]
    assert not path.exists()


def test_notes_say_older_installs_still_run_the_old_updater():
    from changelog_notes import changelog_section, install_instructions

    notes = install_instructions("1.21.0")
    assert "1.20.0" in notes
    assert "1.21.0" in notes
    assert "old updater" in notes
    assert "not code-signed" in notes
    assert "intact" in notes
    changelog = (Path(__file__).resolve().parents[1] / "CHANGELOG.md").read_text(encoding="utf-8")
    section = changelog_section(changelog, "1.21.0")
    assert "v1.20.0 and earlier" in section
    assert "old updater" in section
    assert "only after they install 1.21.0" in section
    assert "not code-signed" in section
    assert "intact" in section
    assert "hashed again" in section
    assert "github.com" in section
    assert "started again" in section
    assert "already published" in section
    assert (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip() == "1.21.1"


def test_installer_launch_is_a_silent_upgrade(tmp_path):
    args = installer_launch_args(tmp_path / "LidarrSoulseek-Setup-1.5.0.exe")
    assert args[0].endswith("LidarrSoulseek-Setup-1.5.0.exe")
    assert "/VERYSILENT" in args
    assert "/CLOSEAPPLICATIONS" in args
    assert "/FORCECLOSEAPPLICATIONS" in args
    assert "/NORESTARTAPPLICATIONS" in args
    assert "/NORESTART" in args
    script = installer_after_exit_script(4321, args, wait_seconds=60)
    assert "$id = 4321" in script
    assert "LidarrSoulseek-Setup-1.5.0.exe" in script
    assert "/FORCECLOSEAPPLICATIONS" in script
    assert "Get-Process -Id $id" in script


def test_update_check_logs_the_decision(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="rummagarr.updater")

    def published(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload("v1.6.0"))

    with httpx.Client(transport=httpx.MockTransport(published)) as client:
        newer = check_for_update("1.4.0", client=client, installed=False)
    assert newer.newer
    assert any(
        record.message == "Update check: current 1.4.0, latest 1.6.0, update available"
        for record in caplog.records
    )

    caplog.clear()

    def same(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload("v1.4.0"))

    with httpx.Client(transport=httpx.MockTransport(same)) as client:
        current = check_for_update("1.4.0", client=client, installed=False)
    assert not current.newer
    assert any(
        record.message == "Update check: current 1.4.0, latest 1.4.0, up to date"
        for record in caplog.records
    )

    caplog.clear()

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    with httpx.Client(transport=httpx.MockTransport(offline)) as client:
        failed = check_for_update("1.4.0", client=client, url="https://example.test/latest")
    assert failed.latest is None
    assert failed.error
    assert any(
        record.message
        == "Update check: current 1.4.0, latest none, check failed: Could not reach GitHub to check for updates."
        for record in caplog.records
    )
    logged = log_update_decision(UpdateStatus(current="1.2.0", error="boom"))
    assert logged is None
    assert any("current 1.2.0, latest none, check failed: boom" in record.message for record in caplog.records)


def test_wait_for_worker_stop_lets_the_thread_finish():
    control = WorkerControl()
    control.start()
    started = threading.Event()

    def run() -> None:
        started.set()
        while not control.is_stopped():
            time.sleep(0.01)

    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(1)
    assert wait_for_worker_stop(control, thread, timeout=2)
    assert control.is_stopped()
    assert not thread.is_alive()

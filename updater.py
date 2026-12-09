"""Check GitHub Releases and install a newer Windows setup program.

The installed app calls the public releases API with no token. A copy started
from source only reports that a newer release exists.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from config_loader import app_version
from process_launch import popen_hidden

log = logging.getLogger("rummagarr.updater")

# T2112/Rummagarr is the public repository. This URL returns the latest published
# release directly. Drafts are not included. If GitHub renames the repository,
# a redirect that stays on api.github.com is followed. The previous name only
# redirects to this same repository, so it is not requested.
LATEST_RELEASE_URL = "https://api.github.com/repos/T2112/Rummagarr/releases/latest"
RELEASE_API_URLS = (LATEST_RELEASE_URL,)
RELEASES_PAGE_URL = "https://github.com/T2112/Rummagarr/releases/latest"
# Shown when the installer cannot be checked. The address is the manual download.
UPDATE_BLOCKED_MESSAGE = (
    "The update was blocked because it could not be verified. "
    "Download the installer yourself from "
    f"{RELEASES_PAGE_URL}"
)
SKIPPED_UPDATE_META = "skipped_update_version"
# browser_download_url is https://github.com/.../releases/download/... and GitHub
# redirects that to one of these content hosts. Asset downloads stay on this list.
GITHUB_DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# New releases publish Rummagarr-Setup only. LidarrSoulseek-Setup is still
# accepted when an older release is the one GitHub returns.
INSTALLER_PREFIXES = ("Rummagarr-Setup-", "LidarrSoulseek-Setup-")
INSTALLER_PREFIX = INSTALLER_PREFIXES[0]


class UpdateError(Exception):
    """The check or the download could not be completed.

    ``blocked`` means checksum verification failed. The installer must not run.
    The message is the plain text the app shows.
    """

    def __init__(self, message: str, *, blocked: bool = False) -> None:
        super().__init__(message)
        self.blocked = blocked


@dataclass(frozen=True, order=True)
class AppVersion:
    """Numeric version. A pre-release sorts before the matching final release."""

    parts: tuple[int, ...]
    final: bool = True
    prerelease: tuple[tuple[int, int | str], ...] = ()

    def __str__(self) -> str:
        text = ".".join(str(part) for part in self.parts)
        if self.final:
            return text
        pre = ".".join(str(token[1]) for token in self.prerelease)
        return f"{text}-{pre}" if pre else text


def parse_version(value: str) -> AppVersion:
    """Parse ``1.4.0`` or ``v1.4.0``. ``1.10.0`` is newer than ``1.9.0``."""
    text = (value or "").strip()
    if text[:1] in {"v", "V"}:
        text = text[1:].strip()
    if not text:
        raise ValueError("Version is empty.")
    main, separator, pre = text.partition("-")
    if not separator:
        main, separator, pre = text.partition("+")
        pre = ""
    numbers: list[int] = []
    for piece in main.split("."):
        if not piece.isdigit():
            raise ValueError(f"Not a version: {value}")
        numbers.append(int(piece))
    if not numbers:
        raise ValueError(f"Not a version: {value}")
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    tokens: list[tuple[int, int | str]] = []
    if pre:
        for piece in pre.split("."):
            if not piece:
                continue
            if piece.isdigit():
                tokens.append((0, int(piece)))
            else:
                tokens.append((1, piece))
    return AppVersion(tuple(numbers), final=not tokens, prerelease=tuple(tokens))


def version_text(value: str) -> str:
    """``v1.4.0`` becomes ``1.4.0`` without changing the published spelling."""
    text = (value or "").strip()
    if text[:1] in {"v", "V"}:
        text = text[1:].strip()
    return text


def is_newer(latest: str, current: str) -> bool:
    return parse_version(latest) > parse_version(current)


def versions_equal(left: str, right: str) -> bool:
    try:
        return parse_version(left) == parse_version(right)
    except ValueError:
        return False


def installer_names_for(version: str) -> tuple[str, ...]:
    text = version_text(version)
    return tuple(f"{prefix}{text}.exe" for prefix in INSTALLER_PREFIXES)


def installer_name_for(version: str) -> str:
    return installer_names_for(version)[0]


def checksum_name_for(installer_name: str) -> str:
    return f"{installer_name}.sha256"


def running_installed() -> bool:
    """True when PyInstaller froze the desktop app. Source runs are not installed."""
    return bool(getattr(sys, "frozen", False))


def github_headers() -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Rummagarr/{app_version()}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


@dataclass(frozen=True)
class UpdateStatus:
    current: str
    latest: str | None = None
    notes: str = ""
    page_url: str = RELEASES_PAGE_URL
    newer: bool = False
    skipped: bool = False
    error: str | None = None
    can_install: bool = False
    asset_name: str | None = None
    asset_url: str | None = None
    asset_size: int | None = None
    checksum_url: str | None = None


def prompt_kind(status: UpdateStatus, *, manual: bool) -> str:
    """Decide what to show after a check.

    ``prompt`` opens the update dialog. ``current`` and ``error`` are for a
    manual check. ``quiet`` means an automatic check should stay out of the way,
    including when the user already skipped this exact version.
    """
    if status.error:
        return "error" if manual else "quiet"
    if not status.newer:
        return "current" if manual else "quiet"
    if status.skipped and not manual:
        return "quiet"
    return "prompt"


def _asset_map(payload: dict) -> dict[str, dict]:
    assets = payload.get("assets") or []
    found: dict[str, dict] = {}
    if not isinstance(assets, list):
        return found
    for asset in assets:
        if isinstance(asset, dict) and asset.get("name"):
            found[str(asset["name"])] = asset
    return found


def _asset_url(asset: dict) -> str:
    url = asset.get("browser_download_url") or ""
    return str(url)


def is_github_download_url(url: str) -> bool:
    """True when ``url`` is HTTPS on a GitHub host that serves release assets."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username or parsed.password:
        return False
    if parsed.port not in (None, 443):
        return False
    host = (parsed.hostname or "").rstrip(".").lower()
    return host in GITHUB_DOWNLOAD_HOSTS


def _github_asset_url(url: str) -> str:
    text = (url or "").strip()
    return text if is_github_download_url(text) else ""


def _asset_size(asset: dict) -> int | None:
    try:
        size = int(asset.get("size"))
    except (TypeError, ValueError):
        return None
    if size < 0:
        return None
    return size


def parse_release(
    payload: dict,
    *,
    current: str,
    skipped: str | None,
    installed: bool,
    platform: str | None = None,
) -> UpdateStatus:
    if not isinstance(payload, dict):
        raise UpdateError("GitHub returned something that is not a release.")
    tag = str(payload.get("tag_name") or "").strip()
    if not tag:
        raise UpdateError("GitHub returned a release without a version tag.")
    try:
        latest_version = parse_version(tag)
        current_version = parse_version(current)
    except ValueError as exc:
        raise UpdateError(f"Could not compare versions: {exc}") from exc
    published = version_text(tag)
    page = str(payload.get("html_url") or f"https://github.com/T2112/Rummagarr/releases/tag/{tag}")
    notes = str(payload.get("body") or "").strip()
    assets = _asset_map(payload)
    names = installer_names_for(published)
    name = names[0]
    installer = None
    for candidate in names:
        found = assets.get(candidate)
        if found:
            installer = found
            name = candidate
            break
    checksum = assets.get(checksum_name_for(name)) if installer else None
    newer = latest_version > current_version
    skipped_this = False
    if skipped and newer:
        try:
            skipped_this = parse_version(skipped) == latest_version
        except ValueError:
            skipped_this = False
    raw_url = _asset_url(installer) if installer else ""
    asset_url = _github_asset_url(raw_url)
    raw_checksum = (_asset_url(checksum) or "") if checksum else ""
    checksum_url = _github_asset_url(raw_checksum)
    asset_size = _asset_size(installer) if installer else None
    system = platform or os.name
    error = None
    can_install = bool(installed and system == "nt" and installer and asset_url and asset_size is not None)
    if installed and newer and not can_install:
        if installer is None:
            error = f"Release {tag} has no {' or '.join(names)} to install."
        elif raw_url and not asset_url:
            error = f"Release {tag} does not point at a GitHub download for {name}."
        elif not asset_url or asset_size is None:
            error = f"Release {tag} is missing the download size for {name}."
        elif system != "nt":
            error = "Updates install only on Windows."
    return UpdateStatus(
        current=version_text(current) or current,
        latest=published,
        notes=notes,
        page_url=page,
        newer=newer,
        skipped=skipped_this,
        error=error,
        can_install=can_install,
        asset_name=name if installer else None,
        asset_url=asset_url or None,
        asset_size=asset_size,
        checksum_url=checksum_url or None,
    )


def _rate_limited(status_code: int, body: str) -> bool:
    text = body.lower()
    if status_code == 429:
        return True
    return status_code == 403 and ("rate limit" in text or "secondary rate" in text)


def _error_status(current: str, message: str) -> UpdateStatus:
    try:
        parse_version(current)
        shown = version_text(current) or current
    except ValueError:
        shown = current
    return UpdateStatus(current=shown, error=message)


def log_update_decision(status: UpdateStatus) -> None:
    """Log the current version, the latest version found, and the decision."""
    latest = status.latest or "none"
    if status.error:
        decision = f"check failed: {status.error}"
    elif status.newer:
        decision = "update available"
    else:
        decision = "up to date"
    log.info("Update check: current %s, latest %s, %s", status.current, latest, decision)


def check_for_update(
    current: str,
    skipped: str | None = None,
    *,
    client: httpx.Client | None = None,
    installed: bool | None = None,
    platform: str | None = None,
    url: str | None = None,
) -> UpdateStatus:
    """GET the latest release. Network and API failures become ``status.error``.

    The request uses T2112/Rummagarr. A redirect is followed only when it stays
    on api.github.com. Any failure other than a missing release stops, so a rate
    limit is not hidden behind a second name.
    """
    if installed is None:
        installed = running_installed()
    urls = (url,) if url else RELEASE_API_URLS
    own_client = client is None
    if own_client:
        client = httpx.Client(follow_redirects=False, headers=github_headers(), timeout=20.0)
    try:
        last = _error_status(current, "No GitHub release has been published yet.")
        for index, candidate in enumerate(urls):
            status = _check_one_release(
                current,
                skipped,
                client=client,
                installed=installed,
                platform=platform,
                url=candidate,
            )
            last = status
            missing = bool(status.error) and status.error.startswith("No GitHub release")
            if missing and index < len(urls) - 1:
                continue
            log_update_decision(status)
            return status
        log_update_decision(last)
        return last
    finally:
        if own_client:
            client.close()


def _stays_on_api_github(url: str) -> bool:
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username or parsed.password:
        return False
    if parsed.port not in (None, 443):
        return False
    return (parsed.hostname or "").rstrip(".").lower() == "api.github.com"


def _api_redirect_target(response: httpx.Response) -> str:
    location = response.headers.get("location")
    if not location:
        raise UpdateError("GitHub redirected without a location.")
    nxt = urljoin(str(response.url), location)
    if not _stays_on_api_github(nxt):
        raise UpdateError("The release check was redirected off api.github.com.")
    return nxt


def _get_release_response(client: httpx.Client, url: str) -> httpx.Response:
    """GET release metadata. Redirects are followed only on api.github.com."""
    current = url
    for _hop in range(5):
        response = client.get(current, follow_redirects=False, headers=github_headers(), timeout=20.0)
        if response.status_code in _REDIRECT_STATUSES:
            current = _api_redirect_target(response)
            continue
        return response
    raise UpdateError("Too many redirects while checking for updates.")


def _check_one_release(
    current: str,
    skipped: str | None,
    *,
    client: httpx.Client,
    installed: bool,
    platform: str | None,
    url: str,
) -> UpdateStatus:
    try:
        response = _get_release_response(client, url)
    except UpdateError as exc:
        return _error_status(current, str(exc))
    except httpx.HTTPError:
        return _error_status(current, "Could not reach GitHub to check for updates.")
    body = response.text
    if response.status_code == 404:
        return _error_status(current, "No GitHub release has been published yet.")
    if _rate_limited(response.status_code, body):
        return _error_status(current, "GitHub rate limit reached. Try again in a little while.")
    if response.status_code != 200:
        return _error_status(current, f"GitHub returned HTTP {response.status_code} while checking for updates.")
    try:
        payload = response.json()
    except ValueError:
        return _error_status(current, "GitHub returned something that is not a release.")
    try:
        return parse_release(
            payload,
            current=current,
            skipped=skipped,
            installed=installed,
            platform=platform,
        )
    except UpdateError as exc:
        return _error_status(current, str(exc))


def parse_sha256_text(text: str) -> str:
    """Read a ``sha256sum`` line or a bare hex digest."""
    line = ""
    for candidate in text.splitlines():
        if candidate.strip():
            line = candidate.strip()
            break
    if line.lower().startswith("sha256:"):
        line = line.split(":", 1)[1].strip()
    token = line.split()[0] if line else ""
    digest = token.lower()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise UpdateError("The published checksum is not a SHA-256 hex digest.")
    return digest


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _blocked(reason: str) -> UpdateError:
    log.error("Update blocked because it could not be verified: %s", reason)
    return UpdateError(UPDATE_BLOCKED_MESSAGE, blocked=True)


def _remove_unverified(path: Path) -> None:
    if not path.exists():
        return
    try:
        path.unlink()
    except OSError:
        log.exception("Could not delete unverified download %s", path)
        return
    log.error("Deleted unverified download %s", path)


def verify_installer(path: Path, expected_size: int, expected_sha256: str | None) -> None:
    """Require the published size and a SHA-256 digest. A missing checksum fails."""
    size = path.stat().st_size
    if size != expected_size:
        raise UpdateError(f"Download is {size} bytes, but the release says {expected_size}.")
    digest = (expected_sha256 or "").strip().lower()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise UpdateError("The release has no usable SHA-256 checksum for this installer.")
    actual = sha256_file(path)
    if actual != digest:
        raise UpdateError("Download checksum does not match the release.")


@dataclass(frozen=True)
class VerifiedDownload:
    """An installer that matched the published SHA-256. ``sha256`` is lowercase."""

    path: Path
    sha256: str


def download_verified(
    status: UpdateStatus,
    dest: Path,
    *,
    client: httpx.Client | None = None,
    on_progress=None,
) -> VerifiedDownload:
    """Download the installer and require a matching SHA-256.

    The update stops when the checksum is missing, cannot be fetched, cannot
    be parsed, or does not match the file, and when the download URL is not
    HTTPS on a GitHub release host. Any failure deletes the partial download,
    including timeouts and unexpected exceptions. A result is returned only
    after the checksum matches. This function does not launch the installer.
    """
    if not status.asset_url or not status.asset_name or status.asset_size is None:
        raise UpdateError("This release has no installer to download.")
    own_client = client is None
    http = client
    if own_client:
        http = httpx.Client(follow_redirects=False, headers=github_headers(), timeout=httpx.Timeout(30.0, read=300.0))
    assert http is not None
    partial = dest.with_name(dest.name + ".part")
    finished = False
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not status.checksum_url:
            raise _blocked("The release has no checksum for the installer.")
        if not is_github_download_url(status.asset_url) or not is_github_download_url(status.checksum_url):
            raise _blocked("The download URL is not a GitHub release URL.")
        _download(http, status.asset_url, partial, on_progress)
        digest = _published_checksum(http, status)
        try:
            verify_installer(partial, status.asset_size, digest)
        except UpdateError as exc:
            if str(exc).startswith("Download is "):
                log.error("Update stopped, installer not started: %s", exc)
                raise
            raise _blocked(str(exc)) from exc
        partial.replace(dest)
        finished = True
        return VerifiedDownload(dest, digest)
    except httpx.HTTPError as exc:
        raise UpdateError("Could not download the installer.") from exc
    except OSError as exc:
        raise UpdateError(f"Could not save the installer: {exc}") from exc
    finally:
        if not finished:
            _remove_unverified(partial)
        if own_client:
            http.close()


def _redirect_target(response: httpx.Response, location: str | None) -> str:
    if not location:
        raise UpdateError("GitHub redirected without a location.")
    nxt = urljoin(str(response.url), location)
    if not is_github_download_url(nxt):
        raise _blocked("The download URL is not a GitHub release URL.")
    return nxt


def _download(client: httpx.Client, url: str, dest: Path, on_progress) -> None:
    timeout = httpx.Timeout(30.0, read=300.0)
    current = url
    for _hop in range(5):
        if not is_github_download_url(current):
            raise _blocked("The download URL is not a GitHub release URL.")
        with client.stream("GET", current, follow_redirects=False, timeout=timeout, headers=github_headers()) as response:
            if response.status_code in _REDIRECT_STATUSES:
                location = response.headers.get("location")
                response.read()
                current = _redirect_target(response, location)
                continue
            if response.status_code != 200:
                body = response.read().decode("utf-8", "replace")
                if _rate_limited(response.status_code, body):
                    raise UpdateError("GitHub rate limit reached. Try again in a little while.")
                raise UpdateError(f"GitHub returned HTTP {response.status_code} while downloading the installer.")
            total_header = response.headers.get("content-length")
            try:
                total = int(total_header) if total_header else 0
            except ValueError:
                total = 0
            done = 0
            with dest.open("wb") as handle:
                for chunk in response.iter_bytes(64 * 1024):
                    handle.write(chunk)
                    done += len(chunk)
                    if on_progress is not None:
                        on_progress(done, total)
            return
    raise UpdateError("Too many redirects while downloading the installer.")


def _download_text(client: httpx.Client, url: str) -> str:
    current = url
    for _hop in range(5):
        if not is_github_download_url(current):
            raise _blocked("The download URL is not a GitHub release URL.")
        try:
            response = client.get(current, follow_redirects=False, timeout=30.0, headers=github_headers())
        except httpx.HTTPError as exc:
            raise UpdateError("Could not fetch the release checksum.") from exc
        if response.status_code in _REDIRECT_STATUSES:
            current = _redirect_target(response, response.headers.get("location"))
            continue
        if response.status_code != 200:
            raise UpdateError(f"Could not fetch the release checksum (HTTP {response.status_code}).")
        return response.text
    raise UpdateError("Too many redirects while downloading the release checksum.")


def _published_checksum(client: httpx.Client, status: UpdateStatus) -> str:
    if not status.checksum_url:
        raise _blocked("The release has no checksum for the installer.")
    try:
        text = _download_text(client, status.checksum_url)
    except UpdateError as exc:
        if exc.blocked:
            raise
        raise _blocked(str(exc)) from exc
    try:
        return parse_sha256_text(text)
    except UpdateError as exc:
        if exc.blocked:
            raise
        raise _blocked(str(exc)) from exc


def installer_launch_args(path: Path) -> list[str]:
    """Silent per-user upgrade.

    ``/CLOSEAPPLICATIONS`` and ``/FORCECLOSEAPPLICATIONS`` tell Inno Setup to
    close Rummagarr instead of cancelling when the program is still open.
    ``/NORESTARTAPPLICATIONS`` keeps Inno from starting a second copy. The
    installer's silent [Run] entry starts the new version once.
    """
    return [
        str(path),
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/SP-",
        "/CLOSEAPPLICATIONS",
        "/FORCECLOSEAPPLICATIONS",
        "/NORESTARTAPPLICATIONS",
    ]


def update_helper_script() -> str:
    """PowerShell 5.1 helper. Paths and the hash are parameters, not embedded text.

    The file is written as UTF-8 with a BOM. PowerShell 5.1 otherwise reads a
    UTF-8 file as the ANSI code page and mangles a non-ASCII path. Parameters
    arrive already parsed, so a curly quote in a path is not a quoting bug.
    """
    return """param(
    [Parameter(Mandatory = $true)][int]$ProcessId,
    [Parameter(Mandatory = $true)][string]$InstallerPath,
    [string]$ExpectedSha256 = "",
    [string]$AppPath = ""
)
$ErrorActionPreference = "Stop"
$logDir = Join-Path $env:LOCALAPPDATA "Rummagarr"
$logFile = Join-Path $logDir "update-helper.log"

function Write-UpdateLog([string]$Message) {
    try {
        if (-not (Test-Path -LiteralPath $logDir)) {
            New-Item -ItemType Directory -Path $logDir -Force | Out-Null
        }
        $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
        Add-Content -LiteralPath $logFile -Value $line -Encoding utf8
    } catch {
    }
}

function Start-PreviousApp([string]$Reason) {
    Write-UpdateLog $Reason
    if (-not $AppPath) {
        Write-UpdateLog "The previous app was not started again because its path was empty."
        return
    }
    if (-not (Test-Path -LiteralPath $AppPath)) {
        Write-UpdateLog "The previous app was not started again because it was not found: $AppPath"
        return
    }
    try {
        Start-Process -FilePath $AppPath | Out-Null
        Write-UpdateLog "Started the previous app again: $AppPath"
    } catch {
        Write-UpdateLog "Could not start the previous app again: $($_.Exception.Message)"
    }
}

try {
    $deadline = (Get-Date).AddSeconds(60)
    while ((Get-Process -Id $ProcessId -ErrorAction SilentlyContinue) -and ((Get-Date) -lt $deadline)) {
        Start-Sleep -Milliseconds 200
    }
    if (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue) {
        Write-UpdateLog "app still running after 60s, continuing"
    }
    if ([string]::IsNullOrWhiteSpace($ExpectedSha256)) {
        Start-PreviousApp "The installer checksum is missing, so it was not started."
        exit 1
    }
    if ([string]::IsNullOrWhiteSpace($InstallerPath)) {
        Start-PreviousApp "The installer path is empty, so it was not started."
        exit 1
    }
    if (Test-Path -LiteralPath $InstallerPath -PathType Container) {
        Start-PreviousApp "The installer path is a folder, not a file, so it was not started: $InstallerPath"
        exit 1
    }
    if (-not (Test-Path -LiteralPath $InstallerPath -PathType Leaf)) {
        Start-PreviousApp "The installer file is missing, so it was not started: $InstallerPath"
        exit 1
    }
    $hashResult = Get-FileHash -LiteralPath $InstallerPath -Algorithm SHA256
    if ($null -eq $hashResult -or [string]::IsNullOrWhiteSpace([string]$hashResult.Hash)) {
        Start-PreviousApp "The installer could not be hashed, so it was not started: $InstallerPath"
        exit 1
    }
    $actual = $hashResult.Hash
    if ($actual.ToLowerInvariant() -ne $ExpectedSha256.Trim().ToLowerInvariant()) {
        Start-PreviousApp "The installer hash does not match. Expected $ExpectedSha256, got $actual. The installer was not started."
        exit 1
    }
    $arguments = @(
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/SP-",
        "/CLOSEAPPLICATIONS",
        "/FORCECLOSEAPPLICATIONS",
        "/NORESTARTAPPLICATIONS"
    )
    $proc = Start-Process -FilePath $InstallerPath -ArgumentList $arguments -PassThru
    if ($null -eq $proc) {
        Start-PreviousApp "The installer did not start."
        exit 1
    }
    # PowerShell 5.1 leaves ExitCode empty unless Handle is read before the wait.
    # An empty code must not be treated as a failure: that starts the previous
    # app as well as the new one.
    $null = $proc.Handle
    $proc.WaitForExit() | Out-Null
    $code = $proc.ExitCode
    if ($null -eq $code) {
        Write-UpdateLog "The installer finished without an exit code. The previous app was not started again."
        exit 0
    }
    if ($code -ne 0) {
        Start-PreviousApp "The installer exited with code $code."
        exit $code
    }
    Write-UpdateLog "The installer finished with code 0."
    exit 0
} catch {
    Start-PreviousApp "The update helper failed: $($_.Exception.Message)"
    exit 1
}
"""


def write_update_helper(path: Path) -> Path:
    """Write the helper as UTF-8 with a BOM so PowerShell 5.1 reads it as Unicode."""
    path.write_text(update_helper_script(), encoding="utf-8-sig", newline="\r\n")
    return path


def update_helper_command(
    script: Path,
    *,
    pid: int,
    installer: Path,
    expected_sha256: str,
    app_path: str,
) -> list[str]:
    """Arguments for ``powershell -File``. Values are parameters, not script text."""
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
        "-ProcessId",
        str(int(pid)),
        "-InstallerPath",
        str(installer),
        "-ExpectedSha256",
        (expected_sha256 or "").strip().lower(),
        "-AppPath",
        app_path or "",
    ]


def helper_log_path() -> Path:
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    root = Path(local) if local else Path.home()
    return root / "Rummagarr" / "update-helper.log"


def append_helper_log(message: str) -> None:
    """Record a helper failure the PowerShell script itself did not get to write."""
    path = helper_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(message.rstrip() + "\n")
    except OSError:
        log.exception("Could not write %s", path)


def ensure_helper_stays_up(proc, timeout: float = 1.0) -> None:
    """Raise when PowerShell exits immediately, before this app closes.

    A script that is blocked or cannot be parsed ends at once. A helper that
    is waiting for this process stays running, and ``wait`` times out.
    """
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return
    message = (
        f"Update helper exited immediately with code {code}. "
        "The installer was not started."
    )
    log.error(message)
    append_helper_log(message)
    raise OSError(message)


def running_app_path() -> str:
    """The installed executable. A source run has nothing to start again."""
    if getattr(sys, "frozen", False):
        return sys.executable
    return ""


# A second copy can open while the helper is still using the update folder.
_UPDATE_FILE_MIN_AGE_SECONDS = 60 * 60


def _folder_in_use(folder: Path) -> bool:
    """True when a file in the folder cannot be moved aside.

    Windows refuses that rename while the helper or the installer has the file
    open. The age check is what protects a folder that is still new.
    """
    try:
        files = [path for path in folder.rglob("*") if path.is_file()]
    except OSError:
        return True
    for path in files:
        probe = path.with_name(f".{path.name}.inuse")
        try:
            os.replace(path, probe)
        except OSError:
            return True
        try:
            os.replace(probe, path)
        except OSError:
            return True
    return False


def _folder_age_seconds(folder: Path, now: float) -> float:
    newest = folder.stat().st_mtime
    try:
        for path in folder.rglob("*"):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                return 0.0
    except OSError:
        return 0.0
    return max(0.0, now - newest)


def cleanup_update_files(temp_root: Path | None = None, *, now: float | None = None) -> int:
    """Remove update helpers and installers left in the temp folder.

    A folder newer than an hour is left, and so is a folder whose files cannot
    be moved. That keeps a running helper's installer in place when another
    copy of the app opens.
    """
    root = Path(temp_root) if temp_root is not None else Path(tempfile.gettempdir())
    if not root.is_dir():
        return 0
    moment = time.time() if now is None else now
    removed = 0
    for folder in root.glob("rummagarr-update-*"):
        if not folder.is_dir():
            continue
        try:
            age = _folder_age_seconds(folder, moment)
        except OSError:
            log.info("Left leftover update files %s", folder)
            continue
        if age < _UPDATE_FILE_MIN_AGE_SECONDS:
            log.info("Left recent update files %s", folder)
            continue
        if _folder_in_use(folder):
            log.info("Left in-use update files %s", folder)
            continue
        try:
            shutil.rmtree(folder)
        except OSError:
            log.info("Left leftover update files %s", folder)
            continue
        removed += 1
        log.info("Removed leftover update files %s", folder)
    return removed


def _spawn_detached(args: list[str]):
    kwargs: dict = {
        "close_fds": True,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        # DETACHED_PROCESS alone still lets Windows Terminal open a window.
        # popen_hidden adds CREATE_NO_WINDOW and SW_HIDE on top of these flags.
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
        kwargs["creationflags"] = flags | breakaway
    return popen_hidden(args, **kwargs)


def recheck_installer(path: Path, expected_sha256: str) -> None:
    """Hash ``path`` again immediately before it is started.

    The worker-stop wait sits between the download check and the launch. A file
    that no longer matches is deleted and the launch does not happen.
    """
    digest = (expected_sha256 or "").strip().lower()
    try:
        actual = sha256_file(path) if path.is_file() else ""
    except OSError as exc:
        raise _blocked(f"Could not re-check the installer before starting it: {exc}") from exc
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest) or actual != digest:
        _remove_unverified(path)
        raise _blocked("The installer changed after it was checked.")


def launch_installer(path: Path, expected_sha256: str = "") -> None:
    """Start the verified installer. On Windows, start it after this process exits.

    The caller has already hashed the file. On Windows the helper hashes it
    again and does not start it when the digest differs. This function does
    not skip either check.
    """
    if os.name != "nt":
        log.info("Starting installer: %s", path)
        _spawn_detached(installer_launch_args(path))
        return
    script_path = path.with_name("rummagarr-update-launch.ps1")
    write_update_helper(script_path)
    command = update_helper_command(
        script_path,
        pid=os.getpid(),
        installer=path,
        expected_sha256=expected_sha256,
        app_path=running_app_path(),
    )
    log.info("Installer will start after this process exits: %s", path)
    try:
        proc = _spawn_detached(command)
    except OSError as exc:
        message = f"The update helper did not start: {exc}"
        log.error(message)
        append_helper_log(message)
        raise
    ensure_helper_stays_up(proc)


def remember_skipped_update(store, version: str) -> None:
    store.set_meta(SKIPPED_UPDATE_META, version_text(version))


def load_skipped_update(store) -> str | None:
    value = store.get_meta(SKIPPED_UPDATE_META)
    return value or None


def wait_for_worker_stop(control, thread, timeout: float = 25.0) -> bool:
    """Ask the worker to stop and wait until its thread has saved state."""
    control.stop()
    if thread is not None and thread.is_alive():
        thread.join(timeout)
        return not thread.is_alive()
    return True

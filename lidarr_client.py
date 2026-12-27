from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from wanted import count_value, optional_id

log = logging.getLogger("rummagarr")

# A slow Tailscale link needs a long read. Retries cover a dropped packet.
_DEFAULT_TIMEOUT = 120.0
_RETRY_STATUS = {429, 502, 503, 504}


class LidarrUnreachable(RuntimeError):
    """Lidarr did not answer. The status line says Lidarr unreachable."""


class LidarrClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout: float = _DEFAULT_TIMEOUT,
        track_concurrency: int = 6,
    ) -> None:
        self.track_concurrency = max(1, min(8, int(track_concurrency or 1)))
        self._client = httpx.Client(
            base_url=base_url,
            headers={"X-Api-Key": api_key, "Accept": "application/json"},
            timeout=timeout,
            limits=httpx.Limits(
                max_connections=self.track_concurrency + 2,
                max_keepalive_connections=self.track_concurrency + 2,
            ),
        )

    def close(self) -> None:
        self._client.close()

    def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None, payload: dict[str, Any] | None = None) -> Any:
        delay = 0.4
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                response = self._client.request(method, f"/api/v1{path}", params=params, json=payload)
            except httpx.TransportError as exc:
                last_error = exc
                if attempt == 3:
                    raise LidarrUnreachable("Lidarr unreachable") from exc
                log.warning("Lidarr %s %s failed (%s); retrying", method, path, exc.__class__.__name__)
                time.sleep(delay)
                delay = min(delay * 2, 8)
                continue
            if response.status_code in _RETRY_STATUS and attempt < 3:
                time.sleep(delay)
                delay = min(delay * 2, 8)
                continue
            response.raise_for_status()
            return response.json() if response.content else None
        raise LidarrUnreachable("Lidarr unreachable") from last_error

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._request("GET", path, params=params)

    def _get_once(self, path: str, params: dict[str, Any] | None = None, timeout: float = 5.0) -> Any:
        """One GET. A downed Lidarr returns None instead of the long retry used by Sync."""
        try:
            response = self._client.request(
                "GET",
                f"/api/v1{path}",
                params=params,
                timeout=httpx.Timeout(timeout, connect=1.0),
            )
        except httpx.TransportError:
            log.warning("Lidarr %s did not answer", path)
            return None
        if response.status_code >= 400:
            log.warning("Lidarr %s returned %s", path, response.status_code)
            return None
        if not response.content:
            return []
        try:
            return response.json()
        except ValueError:
            log.warning("Lidarr %s did not return JSON", path)
            return None

    def _post(self, path: str, payload: dict[str, Any]) -> Any:
        return self._request("POST", path, payload=payload)

    def _put(self, path: str, payload: dict[str, Any]) -> Any:
        return self._request("PUT", path, payload=payload)

    def ping(self) -> dict[str, Any]:
        status = self._get("/system/status")
        return status if isinstance(status, dict) else {}

    def wanted_missing(
        self,
        page_size: int = 250,
        start_page: int = 1,
        max_pages: int = 20,
        on_page=None,
        should_cancel=None,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        # Lidarr often reports totalPages=1 even when more exist. Page until a
        # short page, but only max_pages at a time so a huge wanted list does
        # not block the cycle.
        albums: list[dict[str, Any]] = []
        page = max(1, int(start_page or 1))
        fetched = 0
        exhausted = False
        limit = max(1, int(max_pages or 20))
        while fetched < limit:
            if should_cancel is not None and should_cancel():
                return albums, page, False
            data = self._get(
                "/wanted/missing",
                params={
                    "page": page,
                    "pageSize": page_size,
                    "monitored": True,
                    "includeArtist": True,
                    "sortKey": "releaseDate",
                    "sortDirection": "descending",
                },
            )
            records = data.get("records") or []
            fetched += 1
            if not records:
                exhausted = True
                break
            albums.extend(records)
            if on_page is not None:
                on_page(len(albums))
            if len(records) < page_size:
                exhausted = True
                break
            page += 1
        next_page = 1 if exhausted else page
        return albums, next_page, exhausted

    def tracks_for_album(self, album_id: int) -> list[dict[str, Any]]:
        payload = self._get("/track", params={"albumId": album_id}) or []
        return payload if isinstance(payload, list) else []

    def tracks_for_artist(self, artist_id: int) -> list[dict[str, Any]]:
        """Every track for one artist. Lidarr has no multi-album id on this route."""
        payload = self._get("/track", params={"artistId": int(artist_id)}) or []
        return payload if isinstance(payload, list) else []

    def albums(self) -> list[dict[str, Any]]:
        return self._get("/album") or []

    def artists(self) -> list[dict[str, Any]]:
        payload = self._get("/artist") or []
        return payload if isinstance(payload, list) else []

    def album_by_id(self, album_id: int) -> dict[str, Any] | None:
        payload = self._get(f"/album/{int(album_id)}")
        return payload if isinstance(payload, dict) else None

    def albums_by_foreign_id(self, foreign_album_id: str) -> list[dict[str, Any]]:
        payload = self._get("/album", params={"foreignAlbumId": foreign_album_id}) or []
        return payload if isinstance(payload, list) else []

    def root_folders(self) -> list[dict[str, Any]]:
        payload = self._get("/rootfolder") or []
        return payload if isinstance(payload, list) else []

    def track_files_for_album(self, album_id: int) -> list[dict[str, Any]]:
        payload = self._get("/trackFile", params={"albumId": int(album_id)}) or []
        return payload if isinstance(payload, list) else []

    def manual_import(self, folder: str) -> list[dict[str, Any]]:
        payload = self._get("/manualimport", params={"folder": folder, "filterExistingFiles": "false"}) or []
        return payload if isinstance(payload, list) else []

    def queue_records(self) -> list[dict[str, Any]]:
        """Every page of Lidarr's queue. Used to keep leftovers Lidarr is still handling."""
        records: list[dict[str, Any]] = []
        page_size = 50
        for page in range(1, 21):
            data = self._get(
                "/queue",
                params={
                    "page": page,
                    "pageSize": page_size,
                    "includeUnknownArtistItems": "true",
                },
            )
            chunk = data.get("records") if isinstance(data, dict) else data
            if not isinstance(chunk, list) or not chunk:
                break
            records.extend(item for item in chunk if isinstance(item, dict))
            if len(chunk) < page_size:
                break
        return records

    def commands(self) -> list[dict[str, Any]]:
        payload = self._get("/command") or []
        return payload if isinstance(payload, list) else []

    def albums_for_artist(self, artist_id: int) -> list[dict[str, Any]]:
        return self._get("/album", params={"artistId": artist_id}) or []

    def artist_id_by_name(self, name: str) -> int | None:
        """Local artist id from Lidarr's lookup, not the full artist list."""
        wanted = (name or "").casefold().strip()
        if not wanted:
            return None
        payload = self._get("/search", params={"term": name}) or []
        if isinstance(payload, dict):
            payload = payload.get("results") or payload.get("records") or []
        if not isinstance(payload, list):
            return None
        for item in payload:
            if not isinstance(item, dict):
                continue
            artist = item.get("artist") if isinstance(item.get("artist"), dict) else item
            label = (artist.get("artistName") or item.get("artistName") or "").casefold().strip()
            artist_id = artist.get("id") or item.get("artistId")
            if label == wanted and artist_id:
                return int(artist_id)
        return None

    def artist_library(self, name: str) -> dict[str, Any] | None:
        """Albums and tracks for one artist. None when Lidarr does not answer.

        Uses the lookup and that artist's albums and tracks, not the full artist list.
        Each request is a single attempt so a finished import is not held up by retries.
        """
        wanted = (name or "").casefold().strip()
        if not wanted:
            return None
        payload = self._get_once("/search", {"term": name})
        if payload is None:
            return None
        if isinstance(payload, dict):
            payload = payload.get("results") or payload.get("records") or []
        artist_id = None
        if isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict):
                    continue
                artist = item.get("artist") if isinstance(item.get("artist"), dict) else item
                label = (artist.get("artistName") or item.get("artistName") or "").casefold().strip()
                found = artist.get("id") or item.get("artistId")
                if label == wanted and found:
                    artist_id = int(found)
                    break
        if not artist_id:
            return {"artist_id": None, "albums": [], "tracks": []}
        albums = self._get_once("/album", {"artistId": artist_id})
        if not isinstance(albums, list):
            return None
        tracks = self._get_once("/track", {"artistId": artist_id})
        if not isinstance(tracks, list):
            return None
        return {"artist_id": artist_id, "albums": albums, "tracks": tracks}

    def quality_profiles(self) -> list[dict[str, Any]]:
        payload = self._get("/qualityprofile") or []
        return payload if isinstance(payload, list) else []

    def metadata_profiles(self) -> list[dict[str, Any]]:
        payload = self._get("/metadataprofile") or []
        return payload if isinstance(payload, list) else []

    def finish_command(
        self,
        result: Any,
        timeout: float = 900.0,
        should_cancel=None,
        on_wait=None,
    ) -> dict[str, Any]:
        """Wait until Lidarr finishes a command accepted by POST /command.

        A result with no id is returned as-is. Callers that only need the POST
        to be accepted keep working. A command that never leaves the queue
        comes back with status ``timeout``. ``should_cancel`` ends the wait
        with status ``skipped``. ``on_wait`` is called with the seconds already
        spent and the timeout, so the window can show the countdown.
        """
        body = result.get("body") if isinstance(result, dict) and isinstance(result.get("body"), dict) else result
        if not isinstance(body, dict):
            return {}
        raw = body.get("id")
        try:
            command_id = int(raw) if raw is not None else None
        except (TypeError, ValueError):
            command_id = None
        if not command_id:
            return body
        limit = max(1.0, float(timeout))
        started = time.time()
        deadline = started + limit
        last = dict(body)

        def cancelled() -> bool:
            if not callable(should_cancel):
                return False
            try:
                return bool(should_cancel())
            except Exception:
                log.exception("Could not check whether the Lidarr wait should stop")
                return False

        def report() -> None:
            if not callable(on_wait):
                return
            try:
                on_wait(max(0.0, time.time() - started), limit)
            except Exception:
                log.exception("Could not report Lidarr import progress")

        while time.time() < deadline:
            if cancelled():
                last = dict(last)
                last["status"] = "skipped"
                return last
            report()
            payload = self._get_once(f"/command/{command_id}", timeout=min(20.0, max(1.0, deadline - time.time())))
            if isinstance(payload, dict) and payload.get("id"):
                last = payload
            status = str(last.get("status") or "").casefold()
            if status in {"completed", "failed", "aborted", "cancelled", "canceled"}:
                return last
            if cancelled():
                last = dict(last)
                last["status"] = "skipped"
                return last
            slept = 0.0
            while slept < 1.0 and time.time() < deadline:
                if cancelled():
                    last = dict(last)
                    last["status"] = "skipped"
                    return last
                time.sleep(0.2)
                slept += 0.2
        last = dict(last)
        last["status"] = "timeout"
        return last

    def missing_tracks_on_partial_albums(self) -> list[dict[str, Any]]:
        """Monitored tracks that have no file, on albums that already have at least one file.

        Uses the paged wanted/missing list instead of downloading every album.
        """
        holes: list[dict[str, Any]] = []
        albums, _next, _exhausted = self.wanted_missing(max_pages=20)
        for album in albums:
            try:
                if not isinstance(album, dict) or not album.get("monitored", True):
                    continue
                album_id = optional_id(album.get("id"))
                if album_id is None:
                    log.warning("Skipping album %s: no usable id", album.get("title") or "?")
                    continue
                stats = album.get("statistics") or {}
                files = count_value(stats.get("trackFileCount") if isinstance(stats, dict) else None)
                total = count_value(
                    (stats.get("totalTrackCount") or stats.get("trackCount")) if isinstance(stats, dict) else None
                )
                if files <= 0 or total <= 0 or files >= total:
                    continue
                artist = album.get("artist") or {}
                artist_name = (
                    artist.get("artistName") or album.get("artistName") or "Unknown Artist"
                    if isinstance(artist, dict)
                    else album.get("artistName") or "Unknown Artist"
                )
                title = album.get("title") or "Unknown Album"
                for track in self.tracks_for_album(album_id) or []:
                    if not isinstance(track, dict):
                        log.warning("Skipping a track on %s — %s that is not an object", artist_name, title)
                        continue
                    if not track.get("monitored", True) or track.get("hasFile"):
                        continue
                    if optional_id(track.get("id")) is None:
                        log.warning(
                            "Skipping %s on %s — %s: no usable track id",
                            track.get("trackNumber") or track.get("title") or "?",
                            artist_name,
                            title,
                        )
                        continue
                    holes.append(
                        {
                            "track": track,
                            "album": album,
                            "artist_name": artist_name,
                            "album_title": title,
                        }
                    )
            except Exception:
                log.exception("Skipping album %s while listing missing tracks", album.get("title") if isinstance(album, dict) else "?")
        return holes

    def scan_downloaded(self, path: str) -> Any:
        return self._post(
            "/command",
            {"name": "DownloadedAlbumsScan", "path": path, "importMode": "Move"},
        )

    def wanted_cutoff(self, page_size: int = 50) -> list[dict[str, Any]]:
        """Albums Lidarr already has, but below the quality profile cutoff."""
        data = self._get(
            "/wanted/cutoff",
            params={
                "page": 1,
                "pageSize": max(1, int(page_size or 50)),
                "monitored": True,
                "includeArtist": True,
                "sortKey": "releaseDate",
                "sortDirection": "descending",
            },
        )
        if not isinstance(data, dict):
            return []
        records = data.get("records") or []
        return [item for item in records if isinstance(item, dict)]

    def indexer_schema(self) -> Any:
        return self._get("/indexer/schema")

    def download_client_schema(self) -> Any:
        return self._get("/downloadclient/schema")

    def indexers(self) -> Any:
        return self._get("/indexer")

    def download_clients(self) -> Any:
        return self._get("/downloadclient")

    def add_indexer(self, body: dict[str, Any]) -> Any:
        return self._post("/indexer", body)

    def update_indexer(self, indexer_id: int, body: dict[str, Any]) -> Any:
        return self._put(f"/indexer/{int(indexer_id)}", body)

    def add_download_client(self, body: dict[str, Any]) -> Any:
        return self._post("/downloadclient", body)

    def update_download_client(self, client_id: int, body: dict[str, Any]) -> Any:
        return self._put(f"/downloadclient/{int(client_id)}", body)

    def renames_on_import(self) -> bool | None:
        """True when Lidarr's own import already renames tracks.

        None means the media-management setting could not be read.
        """
        try:
            payload = self._get("/config/mediamanagement")
        except Exception:
            log.exception("Could not read Lidarr's rename-on-import setting")
            return None
        if not isinstance(payload, dict) or "renameTracks" not in payload:
            return None
        return bool(payload.get("renameTracks"))

    def import_failures(self, artist: str) -> list[str]:
        """Queue and history lines for this artist: track-count mismatch or an unmatched release.

        One attempt each. A host that is down does not turn a finished scan into a failure.
        """
        wanted = (artist or "").casefold().strip()
        if not wanted:
            return []
        found: list[str] = []
        found.extend(
            self._problem_pages(
                "/queue",
                {"includeUnknownArtistItems": "true"},
                page_size=50,
                artist=wanted,
            )
        )
        found.extend(
            self._problem_pages(
                "/history",
                {"sortKey": "date", "sortDirection": "descending"},
                page_size=40,
                artist=wanted,
            )
        )
        return found

    def _problem_pages(self, path: str, extra: dict[str, str], *, page_size: int, artist: str) -> list[str]:
        """Every page of queue or history, stopping when a page is short or Lidarr does not answer."""
        found: list[str] = []
        for page in range(1, 21):
            params = {"page": page, "pageSize": page_size, **extra}
            try:
                response = self._client.get(f"/api/v1{path}", params=params, timeout=20.0)
                if response.status_code >= 400:
                    break
                payload = response.json()
            except Exception:
                log.info("Could not read Lidarr %s after import", path)
                break
            found.extend(_import_problem_lines(payload, artist))
            records = payload.get("records") if isinstance(payload, dict) else payload
            if not isinstance(records, list) or len(records) < page_size:
                break
        return found

    def rename_artist_files(self, artist_id: int) -> Any:
        files = self._get("/trackFile", params={"artistId": artist_id}) or []
        ids = [int(f["id"]) for f in files if f.get("id")]
        if not ids:
            return None
        return self._post(
            "/command",
            {"name": "RenameFiles", "artistId": artist_id, "files": ids},
        )


_PROBLEM_WORDS = ("mismatch", "unmatched", "not match", "track count", "different number of tracks", "no files found")


def _texts_from(record: dict) -> list[str]:
    lines: list[str] = []
    for key in ("errorMessage", "status", "trackedDownloadStatus", "eventType", "sourceTitle", "title"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            lines.append(value.strip())
    data = record.get("data")
    if isinstance(data, dict):
        for key in ("message", "reason", "status"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                lines.append(value.strip())
    for item in record.get("statusMessages") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if title:
            lines.append(title)
        for message in item.get("messages") or []:
            if isinstance(message, str) and message.strip():
                lines.append(message.strip())
    return lines


def _names_artist(record: dict, artist: str) -> bool:
    blob = " ".join(
        [
            str(record.get("title") or ""),
            str(record.get("sourceTitle") or ""),
            str((record.get("artist") or {}).get("artistName") or "") if isinstance(record.get("artist"), dict) else "",
            str(record.get("artistName") or ""),
        ]
    ).casefold()
    return artist in blob


def _import_problem_lines(payload: Any, artist: str) -> list[str]:
    records = payload
    if isinstance(payload, dict):
        records = payload.get("records") or payload.get("events") or []
    if not isinstance(records, list):
        return []
    found: list[str] = []
    for record in records:
        if not isinstance(record, dict) or not _names_artist(record, artist):
            continue
        lines = _texts_from(record)
        blob = " ".join(lines).casefold()
        event = str(record.get("eventType") or "").casefold()
        status = str(record.get("trackedDownloadStatus") or record.get("status") or "").casefold()
        failed = event in {"downloadfailed", "albumimportincomplete", "trackfileimportfailed"} or status in {"warning", "error", "failed"}
        if not failed and not any(word in blob for word in _PROBLEM_WORDS):
            continue
        message = next((line for line in lines if any(word in line.casefold() for word in _PROBLEM_WORDS)), "")
        if not message:
            message = next((line for line in lines if line.casefold() not in {artist, status, event}), "")
        if not message:
            message = "import failed"
        if message not in found:
            found.append(message)
    return found

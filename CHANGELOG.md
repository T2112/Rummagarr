# Changelog

All notable changes to this project are documented here.

## [Unreleased]

### Maintenance

- Actions artifact storage was over the account quota, so uploads were refused. `.github/workflows/cleanup-artifacts.yml` deletes workflow-run artifacts whose `created_at` is older than 7 days. It runs every Monday at 06:15 UTC. Actions → Cleanup artifacts → Run workflow starts it with a `days` input (default 7). The job pages through every workflow artifact, logs each deleted name, id, size, and `created_at`, and logs a total. Its token is `actions: write`, and it lists and deletes workflow artifacts only. The Windows installer artifact expires after 7 days. The release job copies that file onto the GitHub Release in the same run, and the published installer remains that release asset.

### Changed

- Source, docs, packaging filenames, the default log, and the logon task use the name Rummagarr. The public GitHub repository is https://github.com/T2112/Rummagarr. GitHub redirects the previous address. Help → Check for updates asks https://api.github.com/repos/T2112/Rummagarr/releases/latest and follows a redirect. It does not call the previous repository name.
- A new config writes `rummagarr.log`. A config that already names `lidarr-soulseek.log` keeps that file, and a config with no log setting keeps an existing `lidarr-soulseek.log` beside it. Backups store the log as `rummagarr.log` and still restore a zip member named `lidarr-soulseek.log`. Settings, the Soulseek login, and the sync list stay in `%LOCALAPPDATA%\Rummagarr` (or `~/.rummagarr`). The first launch still copies them from `%LOCALAPPDATA%\Lidarr Soulseek` or `~/.lidarr-soulseek` when the Rummagarr folder has no config yet.
- The Windows logon task is `RummagarrWorker`. `register-task.ps1` removes `LidarrSoulseekWorker` when it registers the new task. `uninstall.ps1` removes both. `RUMMAGARR_HOME` and `RUMMAGARR_CONFIG` override the data folder and the config file. `LIDARR_SLSK_HOME` and `LIDARR_SLSK_CONFIG` still apply when the new names are unset.
- The installer id and the program mutex are unchanged, so this setup replaces the existing install instead of sitting beside it, and a running copy still closes for the upgrade.
- Releases keep publishing `Rummagarr-Setup-<version>.exe` only. An installed 1.10.0 through 1.12.x looks for that file first, so it can update. A 1.9.4 or earlier install looks only for `LidarrSoulseek-Setup-<version>.exe`, which 1.19.0 stopped publishing. That install needs one manual download of the current setup.

## [1.21.3] — 2026-12-09

### Fixed

- A share scan submitted at the same moment the pool is stopping no longer sits unfinished. The job is placed on the queue under the same lock that records the stop, so a reconnect cannot wait on that scan until the next one is scheduled. `SystemExit` and `KeyboardInterrupt` in a scan thread are not stored on the job. They end that thread.
- Closing the window during a share scan no longer holds the process until the scan finishes. 1.21.2 marked the scan threads as daemons, but it still registered them with CPython's thread-pool exit hook. That hook joins the threads when the interpreter exits, daemon or not, so a directory walk already in progress could still run past the update helper's 60 second wait. The scan now uses its own queue and plain daemon threads that the interpreter does not join. `shutdown` returns immediately, including the `shutdown()` call aioslsk makes. An in-progress scan cannot hold exit.
- If Rummagarr is still running when the helper has waited 60 seconds, the helper logs `app still running after 60s, continuing` and goes on. A missing or empty installer checksum is checked inside that same path, so the reason is written to `%LOCALAPPDATA%\Rummagarr\update-helper.log` and the previous app is started again. The installer is not started. The SHA-256 check still fails closed.

### Changed

- aioslsk is pinned to `>=1.6.3,<1.8`. The scan pool is passed through aioslsk's `executor_factory` argument.

## [1.21.2] — 2026-12-09

### Fixed

- Closing the window no longer leaves the Rummagarr process running for about two minutes. aioslsk cancels its tasks, then `SharesManager.stop` calls `executor.shutdown()` and waits for the share-scan pool. Those threads are not daemons, so the process stays up after the window is gone. A large scan takes longer than the update helper's 60 second wait, and the installer then force-closes the app. The share scan now runs on daemon threads. Shutdown drops that pool without waiting, gives a cancelled scan two seconds to notice, and gives the Soulseek client ten seconds to disconnect. An in-progress scan cannot hold the process open. Exit stays well under 60 seconds, so the helper can see the process end before it starts the installer.
- A helper failure that points at a folder, a missing file, or an empty path now says so in `%LOCALAPPDATA%\Rummagarr\update-helper.log`. `Get-FileHash` is only called on a file. A folder used to make PowerShell log `You cannot call a method on a null-valued expression`. The installer is still not started, and the previous app is started again. A hash that cannot be read is the same failure. The SHA-256 check is otherwise unchanged.

## [1.21.1] — 2026-12-08

### Fixed

- A silent upgrade while Rummagarr is open no longer stops with exit code 1. Inno Setup's "Setup has detected that Rummagarr is currently running" box is answered with Cancel when `/SUPPRESSMSGBOXES` is set, and that cancel was the exit. Update now stops active downloads first. A transfer aioslsk will not abort is treated as stopped, so the log does not say `Could not abort <file>`. Partial files follow Clean up failed downloads: they are deleted on purpose when that option is on, and left in Incomplete so the next run can resume them when it is off. A file that is still open is left to resume. The app then exits. On Windows a helper starts the installer only after this process is gone, so the single-instance mutex is released first. The helper is saved as UTF-8 with a BOM and receives the process id, the installer path, and the expected SHA-256 as parameters. It hashes the installer again and does not start it when the hash differs. It writes `%LOCALAPPDATA%\Rummagarr\update-helper.log`. The helper reads the process handle before it waits, so a finished install is not treated as a missing exit code and the previous app is not started again. If the installer does not start or exits with a code other than 0, the helper starts the previous app again. A helper that exits immediately is logged from the app, and the worker is started again. A failed check clears the update-stop flag before that restart, so the next album can still be imported. A finished album is still imported when Stop is clicked after every file has completed. The next launch removes update files in the temp folder that are more than an hour old and are not still in use. The installer also sets `CloseApplications=force` and the updater passes `/CLOSEAPPLICATIONS` and `/FORCECLOSEAPPLICATIONS`. A silent install skips the mutex check that defaults to Cancel and closes the open program instead. The silent [Run] entry starts the new version once. `RestartApplications` stays off so that start is not done twice.
- The firewall task no longer shows a message box during `/SILENT` or `/VERYSILENT`. That box is drawn by the installer's own script, so `/SUPPRESSMSGBOXES` does not hide it. When the task is selected, a silent install updates an existing Windows Firewall rule in place if it is allowed to, and leaves the rule unchanged if it is not. The install continues either way. When a rule cannot be updated, the firewall script exits with that netsh code, and the installer does not log the task as finished. The script updates with `set rule` and adds the rule only when it is missing. It does not delete a rule first. An interactive install still asks, then shows the Windows approval prompt. `/MERGETASKS=firewall` selects the task. `/MERGETASKS=!firewall` skips it. The task is still off until someone chooses it, and a previous choice is remembered.
- Help → Check for updates logs the current version, the latest version it found, and the decision. The decision is `up to date`, `update available`, or `check failed` with the reason. A check that cannot reach GitHub logs `latest none` and the reason.

### Security

- The SHA-256 check is unchanged. The installer still has to match `Rummagarr-Setup-<version>.exe.sha256` from the same GitHub release. A missing, unreadable, or different checksum still deletes the download and does not start the installer. The file is hashed again immediately before the helper is written. Downloads stay on HTTPS from github.com, objects.githubusercontent.com, or release-assets.githubusercontent.com.

### Changed

- The installer id is still `{7C3E9A2B-5F14-4D8E-9A6C-2B1F0E4D8A77}` and `UsePreviousAppDir` is on, so an existing install stays in its folder. Copies that live in `%LOCALAPPDATA%\Programs\Lidarr Soulseek` stay there. The interactive mutex name is still `LidarrSoulseekMutex`.

## [1.21.0] — 2026-12-09

### Security

- Help → Check for updates fails closed. The installer must match `Rummagarr-Setup-<version>.exe.sha256` from the same GitHub release. If that checksum is missing, cannot be fetched, cannot be parsed, or does not match the download, the update stops. The file is deleted and the installer is not started. The app says the update was blocked because it could not be verified, and links to the releases page for a manual download.
- The downloaded installer is hashed again right before it is started. If the file changed while the worker was stopping, it is deleted and not started. A worker that was running is started again. If that thread is still stopping, the message says to click Start.
- The installer is downloaded only over HTTPS from github.com, objects.githubusercontent.com, or release-assets.githubusercontent.com. A redirect to any other host is refused. A redirect while reading the release is followed only when it stays on api.github.com.
- The checksum shows that the download is intact: the bytes match the file on that GitHub release. It does not show who made the installer. The installer is not code-signed.
- Installed copies of v1.20.0 and earlier still run the old updater, which can skip a missing checksum. The checksum protection starts working only after they install 1.21.0. That install is a manual download of Rummagarr-Setup-1.21.0.exe.

### Changed

- A new release is created as a draft. The installer and its checksum are uploaded, then downloaded again and compared, and the release is published only after they match. A mismatch or a failed download leaves the release a draft. Check for updates reads the latest published release, so a draft is not offered. If that tag is already published, the workflow leaves the live release alone and fails instead of turning it back into a draft. Draft assets are downloaded with up to five tries, because they can take a moment to appear.

## [1.20.0] — 2026-11-15

### Added

- Settings → Behavior → Skip users who need a reply is on until turned off. When a Soulseek user asks Thomas to prove he is human, or refuses a transfer, or leaves it queued with no bytes, Rummagarr holds that user and tries the file from another user. It does not send a chat reply. Status marks that user needs a reply and shows the message they sent. Release, or the hold timer, puts their albums and tracks back in the queue. Hold those users for and Queued with no progress set the timer and how long a silent queue waits. The ban list, blocklist, daily cap, and per-user wait are unchanged. Turning the option off leaves downloads as they were.

## [1.19.1] — 2026-10-18

### Added

- Settings → Behavior → Lidarr import chooses how often finished artists are imported: Off (manual), After each album, After each artist, or On a timer. Import interval is the timer. Import timeout is how long to wait for one artist.

### Fixed

- A Lidarr import that does not finish no longer holds the worker on that artist. After the timeout, Rummagarr logs it, flags that artist, and moves on. Status shows the wait, such as Waiting on Lidarr import (3/10 min). Status has Retry import and Skip for that artist.

## [1.19.0] — 2026-10-16

### Added

- Download all missing, Download all wanted, and any queue of many files checks and queues on a background task. The window stays responsive. A progress window shows the count, such as 120/480, and Cancel stops the rest. Files already queued stay queued.

### Changed

- New releases publish `Rummagarr-Setup-<version>.exe` only. Check for updates still installs an older setup file when that is the one attached to a release. The installer id is unchanged, so an older install upgrades in place, and settings are still copied from the previous data folder.
- Help → Check for updates and the README use https://github.com/T2112/Rummagarr (published then as T2112/rummagarr). If that repository is not published yet, the update check tries https://github.com/T2112/lidarr-soulseek.

## [1.18.3] — 2026-10-16

### Changed

- Help → About → Donate opens https://github.com/sponsors/T2112.
- The README explains what Rummagarr does, shows the app, and walks through Lidarr and Soulseek setup. It also covers the Windows SmartScreen prompt (More info, then Run anyway, or Unblock-File) and says to download only music you have the rights to. Questions go to GitHub Issues. The Sponsor link is on that page.
- GitHub Issues has a bug report and a feature request. The bug report asks for the app version, the Windows version, the steps, and the crash bundle from Help → Open crash folder.

## [1.18.2] — 2026-10-16

### Added

- Settings → Behavior → Suggest favorite users turns favorite suggestions off. The choice is saved in config.toml. Suggestions stay on until this is turned off.

### Fixed

- Favorite suggestions no longer stack a window per user. One prompt lists everyone who is waiting. Add and Not now apply to the selected user. Closing the prompt leaves the rest queued until someone new qualifies, and then one prompt shows the whole list. Don't ask again turns Suggest favorite users off.

## [1.18.1] — 2026-10-15

### Fixed

- Search order is easier to read. The label, the order menu, and Ascending / Descending use the same high-contrast text as the other settings, in Dark and in Light.

## [1.18.0] — 2026-10-15

### Added

- Messages shows private Soulseek messages. The list keeps who wrote, and an unread count sits on the Messages item in the sidebar. Opening a conversation marks it read. Send works from the compose box only. Chat rooms stay off.
- Settings can save a local crash bundle. It is off until turned on. An unexpected error then writes a zip next to the log. The zip stays on this PC and is not uploaded. Passwords and API keys are removed. Help → Open crash folder shows that folder.

## [1.17.0] — 2026-10-15

### Added

- The download limits window saves three numbers on this PC: max files, total size, and how many files one user can finish per day. A stricter number in that user's profile still wins. When today's cap for that user is already used, nothing else is queued from them. The worker skips that user for the rest of the day and does not add them to the blocklist.
- A user who has finished 3 downloads is suggested as a favorite on Status. Add puts them in Priority users. Not now leaves them off and does not ask again. A favorite is never added on its own.
- Status lists those notices: a favorite suggestion, a daily cap, and a finished browse download.

## [1.16.0] — 2026-10-15

### Added

- Browse → Download all missing queues the wanted files that user has. A limits window shows the file cap, the size cap, one file at a time, and the pause between files. A number in the user's profile is used when it is stricter than Rummagarr's own cap. Uploads that are off, or only for a list, are not queued. Their queue ceiling is respected. Files go one at a time, with a pause between them, and a second browse download waits until the first finishes.
- Stats lists finished downloads by user, album job counts, and uploads from this PC.

## [1.15.0] — 2026-10-15

### Added

- Browse shows one Soulseek user's profile and share list. The profile card has status, free slot, queue, upload permission, and the description. The folder tree opens one level at a time, and the list is saved so the next look does not ask the peer again until Refresh. A folder that names a missing Lidarr album is marked Wanted. Search can open that user from a selected file.
- Help → Setup check reviews the Lidarr URL, API key, Soulseek login, ports, and folders before a search is sent. The first launch opens it when something still needs attention. Test Lidarr asks the server from that window.
- Help → Backup settings writes a zip of the settings and the local database. Restore replaces those files and leaves the music folders alone. A backup member that names another folder is ignored.
- Help → About has a Donate button. The link is not set yet.

## [1.14.0] — 2026-10-15

### Added

- Rummagarr can act as a Lidarr indexer and download client. Settings → Bridge listens on one local port and speaks Torznab plus the qBittorrent Web API 2.11.2. Lidarr already imports a finished album from qBittorrent, so Search and Interactive Search show Soulseek results and the grab, queue, and history path stays Lidarr's. A SABnzbd shim would need a fake NZB for every grab, and Synology Download Station's API is narrower, so qBittorrent is the client Lidarr already tests. Add to Lidarr registers both. The standalone worker still runs when the bridge is off.
- Quality upgrades are opt-in. Albums below the quality profile cutoff, such as MP3 on a lossless profile, are re-searched on a schedule. Lidarr's own import replaces the old file.
- Library health lists albums missing tracks, edition titles that disagree, audio files in the complete folder's root, and leftovers in Review. Re-search, Rescan, and Delete (with a confirm) sit on that page.
- Discord and ntfy webhooks, plus a Plex or Jellyfin library refresh, can run on import or when files move to Review. Test notification sends the same way.
- The Wanted dashboard counts missing albums by artist, tag, and decade, estimates how long the queue would take at the last 7 days' rate, and lists who is queued next.
- Settings can keep more than one Lidarr instance. The selected instance is the URL, API key, and scan path Rummagarr uses. Dry run records what would be grabbed and does not download. A Lidarr grab in dry run stays paused so Lidarr does not import it.
- The bridge can listen on this PC only, on every interface, or on one address such as Tailscale (100.x). Add to Lidarr registers the address Lidarr can reach, and that address can be typed over the detected Tailscale IP. When the bridge is not limited to this PC, the API key is required on every request except the qBittorrent version check Lidarr sends before login, and that key is the download-client password. The installer and Settings can add a Windows Firewall rule for the bridge port. Path Lidarr sees is the UNC path or mapped drive Lidarr uses for the same complete folder.

## [1.13.0] — 2026-10-15

### Added

- Settings → Behavior has Search order and an Ascending / Descending toggle. The same controls sit on Status and Wanted. The choice is saved in `config.toml`.
- The worker's next artist follows that order: artist name, missing tracks, missing albums, recently added to Lidarr, album release date, least recently tried, or Lidarr order (monitored, then recently added). Lidarr order, descending, is the default.
- Missing tracks, ascending, finishes a small gap before an artist who is missing hundreds of files. Albums inside that artist follow the same rule, smallest gap first, and that album's songs stay with it.
- The Wanted list uses the same order. The tag filter and artist cooldowns are unchanged.

## [1.12.0] — 2026-10-14

### Added

- A download that fails or times out tries the next best Soulseek user in the same visit. That user and folder are remembered on a blocklist. Settings → Blocklist can remove one row or clear the list.
- A FLAC whose bitrate is far too low, or whose spectrum cuts off like a lossy file, is treated as fake. That user is blocklisted and the next user is tried.
- MusicBrainz album, release-group, and recording ids are written on the staged files before Lidarr imports them.
- Live, compilation, single, and bootleg albums are skipped unless Settings allows that type or the artist's Lidarr metadata profile allows it. The Status line says why an album produced no search.
- Each Start writes a run summary: grabbed, imported, moved to Review, and failed with the reason. The Status card shows the counts, and the same text is saved as `run-summary.txt` next to the log.
- The folder Rummagarr prefers can be filled from another format in the same folder when that format is missing a wanted track.
- A free-slot match that is still a weak score waits a few seconds for a stronger folder before the search ends early.
- The in-app update prompt shows the changelog section for the new version.

### Changed

- Lidarr's DownloadedAlbumsScan and RenameFiles commands are waited on before the wanted list is read back. An album is marked imported only after Lidarr shows the files. A failed or timed-out scan moves the files to Review.
- Album searches use the track list saved at Sync. Lidarr is asked for tracks only when that list is missing.
- The album cap pauses until the next day instead of stopping the worker. It counts a search only after Soulseek accepts it. Skipped albums are not counted.
- The next artist is chosen in one database query. The worker can search the next artist while Lidarr is still scanning, and waits for the wanted resync.
- A year is included in the Soulseek query when it is this calendar year or earlier. Only a year in the future is left off.
- Albums at a time defaults to 3, matching the example config. Albums per cycle defaults to 1.
- Queue and history failures are read past the first page.

### Fixed

- A file already in the download folder is no longer marked imported. It stays staged until Lidarr shows it.
- Locked Soulseek files are left out of the folder that is scored.
- An album already marked partial is not searched as a full album again.

## [1.11.0] — 2026-10-13

### Added

- Download all wanted asks with a checklist. Don't ask again saves that choice, and Settings → Behavior → Ask before download all wanted turns the popup back on.
- Each album follows its Lidarr quality profile (Any, Lossless, or Standard). One format is downloaded for that album, from one user, and anything below the profile cutoff is skipped.
- Matches use the file duration as well as the filename, and a studio recording is preferred to a live or remix cut unless the Lidarr title asks for one.
- A free-slot match can be scored and downloaded before the full search wait ends.
- An album whose search never reached Soulseek is tried again after reconnect, and that artist is not put on the multi-day cooldown.
- Behavior shows formats, the artist retry period, the wait before the next artist, and conversion first. The rest is under Advanced.
- Albums per run caps how many album searches one Start will begin. Monitored and recently added artists go first. Only this Lidarr tag limits the list when it is filled in.
- After an automatic import, a Lidarr queue or history failure (a track-count mismatch or an unmatched release) is kept on the Status card, the files are moved to a Review folder, and the next search skips that Soulseek user.
- The Status card has a Details toggle for the login and server line. Downloads that are already running are not labeled Soulseek offline.
- Lidarr requests use a longer timeout, retry with a pause between tries, and lookup or paged routes instead of the full artist list. When Lidarr does not answer, the status line says Lidarr unreachable.

### Fixed

- Wanted, Search, Shared, and the Status lists stretch to the bottom of the window in Dark and Light, including after the window is resized.
- After an automatic Lidarr import, that artist's wanted albums and track files are read back from Lidarr before the next artist is searched. Albums and tracks Lidarr now has are not downloaded again. An album whose files are already queued or already in the download folder is not queued again.
- Converting a download with ffmpeg, and launching the installer, no longer opens a blank console window. On Windows 11 that window was Windows Terminal, titled with a path under AppData\Local, and it took the keyboard. Child processes are started with CREATE_NO_WINDOW and a hidden window.

### Changed

- The last automatic import result, including the Lidarr error, stays on the Status card until the next artist visit finishes.

## [1.10.0] — 2026-10-13

### Added

- The desktop app, installer, Start menu shortcut, desktop shortcut, and Add/Remove Programs entry are named Rummagarr. The setup file is `Rummagarr-Setup-<version>.exe`. The GitHub repository name is unchanged.
- Status has a checkbox, **Auto-import to Lidarr after each artist**. It is saved in `config.toml` and starts off. When it is on, and an artist queued downloads, Rummagarr asks Lidarr once — when that download queue is empty — to run DownloadedAlbumsScan on the download folder with import mode Move, then RenameFiles for that artist when Lidarr did not already rename on import. Leaving the queue empty does not scan again. The status line says `Importing <artist> into Lidarr...`, then that the import finished or failed. The scan runs beside the worker, so the next artist is not held up. Errors are written to the log.
- The window uses a dark sidebar (Status, Wanted, Search, Shared, Settings) with flat cards and dense tables. Settings has a Dark / Light theme. Dark is the default. The choice applies immediately and is saved in `config.toml`. The app and installer use the teal R icon.

### Changed

- An upgrade from Lidarr Soulseek uses the same installer id, so the new setup replaces the old one. The program mutex is unchanged, so a running 1.9.4 closes for the upgrade. The first launch copies `config.toml`, the database, and the log from `%LOCALAPPDATA%\Lidarr Soulseek` (or `~/.lidarr-soulseek`) into the Rummagarr folder when that folder has no config yet.
- Help → Check for updates accepts `Rummagarr-Setup-<version>.exe` and, if that file is not on the release, `LidarrSoulseek-Setup-<version>.exe`. A published release includes both names, so 1.9.4 can download `LidarrSoulseek-Setup-1.10.0.exe` and install this version.

## [1.9.4] — 2026-10-12

### Added

- Search → Download all wanted works with no user selected. After an artist search it reads every result, finds that artist's wanted albums and tracks, and queues the best source for each. A folder that already has every wanted song anyone is sharing for an album is kept together from that one user. Otherwise each missing song comes from another user. Free slot, then speed, then the format and bitrate from Behavior decide which source wins. A file already downloaded or queued, or the same path twice, is not queued again. The status line and the log say how many wanted items matched, from how many users, and how many were not found. Select a user, or one of their files, and the button still downloads only that user's matches. The button's hover note says which of the two it will do.

### Fixed

- The check that parallel Lidarr track lookups overlap could take about 89 seconds and fail, so the 1.9.4 release was not published. The lookups did overlap. Closing the window left its fields and checkbox images for the garbage collector. A lookup thread then deleted them, and Tcl waits one second per object for a main loop that is not running. Closing the window now drops those objects on the main thread.
- Automatic search could stay on "Waiting for retry period (next artist in 5s)" and never send another FileSearch. Manual search and downloads already queued still worked. An artist with nothing to send — a wanted row with no albums or songs, a partial album with no missing tracks, or an album already imported — still looked ready. The short wait before the next artist started over, so the countdown never reached a search. That wait now runs only after a search was sent. When it reaches 0, the next artist who has something to search is searched. If every artist is actually waiting, the status names the earliest one and counts down the real time left. A cooldown saved by an older version under an "artist:" id is included in that time. A pass that sends no search does not mark the artist as visited.

## [1.9.3] — 2026-10-12

### Fixed

- A search was never sent, and the Status tab stayed on "Starting the next artist" while still saying Soulseek was connected. Wait before next artist set to 0 returns to the worker immediately. When every artist was already on the retry cooldown, the saved list still looked ready, so that return never slept and never gave the Soulseek connection a turn. The cooldown check now uses the same artist id as the saved list. A pass that does not send a search waits 30 seconds, writes the reason, and tries again. A FileSearch that the server does not accept within 20 seconds is logged and skipped.
- The Status line says Soulseek is connected only while the server connection is up and the worker loop has had a turn in the last few seconds. Otherwise it says the session is down or the loop is behind. The line under it, and the log at each search, report login, server state, listen port, loop lag, share scan, share file count, distributed parent, and whether a search is already being sent.

## [1.9.2] — 2026-10-12

### Fixed

- A Search for a common artist stayed on "Searching…" and listed nothing. The same happened to automatic searches for wanted albums. 1.9.0 indexes the shared library. Until a distributed parent is chosen, the Soulseek server sends this client every search on the network, and answering one walks that index. Those answers ran on the same loop that sends our search and accepts the peers who reply. A large index, or a stream of those searches, never gave the loop a turn, so our search was not sent and the replies were not read. 1.9.1 paused during the share scan, which does not move those answers off the loop. Incoming share queries now run on a side thread, two at a time. Further ones are dropped. The loop keeps sending our search and reading replies. The scan still pauses between files.
- A search that finishes with nothing leaves the Search tab, instead of staying on "Searching…". The status and the log say why. Examples: not logged in, the server connection is down, the listen port is closed, the client is sharing 0 files, the share scan has not reported files yet, peers answered but every file was locked, or the search was sent and no peer answered. If Soulseek does not accept the search within 30 seconds, the status says it was not sent.
- A share report that has files but 0 folders is sent as 1 folder. Other clients ignore searches from a client that reports files in zero folders. A report of 0 files is left as 0 and written to the log. Inventing a file count is the same kind of misreport.

## [1.9.1] — 2026-10-12

### Fixed

- Behavior → Wait before next artist was already in the installed app, directly under a long list of other options. On a normal Windows window it sat below the visible area. The mouse wheel also stopped working as soon as the pointer moved onto the fields, so the page could not be scrolled to it. The control is now at the top of Behavior, directly under Artist retry period, and it still accepts 0. The mouse wheel scrolls that tab when the pointer is over the fields.
- A Search could finish with nothing to show even though peers had answered. The share scan added in 1.9.0 built its file index on the same loop that reads incoming search replies, and it did not pause while doing that. Replies sat unread until the Search tab gave up and dropped the request. The scan now lets that loop read replies while it indexes. The log line `Search 'query': N peer replies, M files shown, K locked files not shown` separates "nobody answered" from "answered, but nothing was listed". Upload slots, speed limits, "share only with users who share", and the minimum peer file count still apply only when someone downloads from you.

## [1.9.0] — 2026-10-11

### Added

- Settings → Sharing sets upload slots, how many files and how many megabytes one user may queue, a global upload speed and an optional per-user speed, a priority list, and whether to share only with users who already share files. Soulseek reports that as a file count. The same limits are enforced when a peer asks for a file, not only in the window. A user who goes past the queue can be ignored. Shared folders can be added and removed, then rescanned, and the scan reports the file and folder counts.
- The Shared tab lists uploads: user, file, size, progress, speed, status, and time. Finished uploads stay in the history. Totals count files and bytes for today and for all time. A row can be paused, resumed, or cancelled, and every upload from that user can be cancelled. Ban ignores the user. Pause all uploads holds every upload.
- Search can download every current file from a user, or only the ones that match the Wanted list. Download all wanted opens a checklist grouped by album, checked by default. Queued files are linked to the Lidarr album or track. Matching uses the same accent folding and filename threshold as automatic search, and it only reads wanted rows for artists named in that user's paths.

### Changed

- Wait before next artist on the Behavior tab is the wait in "Waiting for retry period (next artist in 5m)". It can be 0, which starts the next ready artist immediately and does not show that notice. Artist retry period is unchanged: it is the number of days to skip an artist after a visit. Both apply on the next pass. A zero wait does not spin the loop while every artist is still on that longer skip.
- The selected tab is larger, with more padding and a bold label. Inactive tabs are smaller. The selected-state expand no longer eats that padding. Main tabs, Search tabs, and Settings tabs use the same style.

### Fixed

- A shared folder was never indexed. The client listened on the configured ports, but it did not scan `share_dir`, so searches, browse requests, and uploads saw no files and the server was told the share was empty. The scan now runs after login, then reports the real counts. Listening still needs the firewall script and, when UPnP does not open the ports, a forward of both TCP ports. Pause leaves the session up. Stop closes it.
- Individual track scoring treated `.flac` and `flac` as different, so a matching audio file could be rejected as not audio. The comparison now ignores the dot.

## [1.8.0] — 2026-10-11

### Added

- The Status tab names what the worker is doing. It stays on Idle only when nothing is selected. A search shows the artist and album, which query is running, how many results have arrived, and how long the step has taken. The same text is on the browser status page.
- Search is a new tab for typing a Soulseek query yourself. Results show up while they arrive, grouped by user, with speed, free slot or queue, size, bitrate, length, and format. Filter the list, then download a file or a folder into the same queue Lidarr already imports from. It uses the worker's Soulseek login.
- Each Wanted row has a magnifying glass. Click it to open Search with that artist, album, or song already filled in. A download from that search is tied to the Lidarr album or track.

## [1.7.1] — 2026-10-11

### Fixed

- Wanted checkboxes respond to a click. The handler asked which part of the row was clicked with the wrong arguments, so Tk discarded every click on a box. Each row now draws a checkbox image, which shows on Windows 10 and 11 without a special font. Click the box to toggle it. Click the rest of the row to select it. Space toggles the selected row. A click still saves while Sync is running, and the next page does not turn it back on. An artist box checks or unchecks that artist's albums and songs, and shows a mixed mark when only some of them are checked.

## [1.7.0] — 2026-10-11

### Changed

- The Wanted list is stored in `state.sqlite3` and opens from that file. Launch does not call Lidarr. Sync walks Lidarr page by page and writes each page as it arrives, so the list can be searched and checked while the rest is still loading. A later Sync reads the wanted/missing pages again, because that API has no changed-since filter, and requests tracks only for albums whose album-level fields changed. Those lookups are one request per artist (`GET /api/v1/track?artistId=`) and run several at a time. A cancelled or crashed Sync continues where it stopped. Behavior → Lidarr requests at once sets that concurrency. Unchanged rows are not rewritten, and albums Lidarr no longer returns are removed when the page walk finishes.
- The Wanted tab asks the database for the rows on screen. Filters, sorting, the artist search box, and the selected counts are SQL queries. Select all for the current view is one update, and scrolling asks for the next page by key instead of skipping millions of rows. The worker picks the next checked artist from an index instead of loading the list into memory.

## [1.6.0] — 2026-10-10

### Fixed

- The Wanted tab no longer locks up the window on a large Lidarr list. Sync runs off the UI thread, shows progress such as "Syncing 45,000 / 100,000", and can be cancelled.
- The list only draws the rows on screen. Checkboxes, Select all, the artist / album / song filters, and column sorting stay, and they no longer walk the whole list once per row.
- Selections are saved in one database transaction. The worker looks up the focused artist's albums and songs from an index instead of rescanning the full wanted list on every pass.

## [1.5.0] — 2026-10-10

### Added

- Soulseek searches fold accented and symbolic names to ASCII (`Mötley Crüe` is also searched as `Motley Crue`, and the same for Beyoncé, Sigur Rós, Queensrÿche, Blue Öyster Cult, Björk, P!nk, Ke$ha, and `&` / `and`). The original spelling is searched too when it differs, and up to three Lidarr artist aliases already on the album are extra search terms. Match scoring uses the same folding. A folder that is a different artist still fails.
- Settings has a Behavior tab for the options that used to be config-file only: concurrent albums, the artist retry period, quality and format preferences, ffmpeg conversion, polling, timeouts, the status page address, history size, and the update check. Each field has a range and a short explanation. Restore defaults puts them back without clearing the login. Search and download changes apply on the next pass. Connection, folders, and the status page ask you to stop and start the worker.

## [1.4.1] — 2026-10-10

### Fixed

- Wanted sync no longer fails when Lidarr sends a non-numeric track number such as `A1`, `B12`, or `1a`. Those numbers stay on the row and sort by side, then number. A row with no usable id is logged and skipped, and the rest of the sync still finishes.

## [1.4.0] — 2026-10-10

The installed app can update itself from GitHub Releases.

### Added

- On launch, the desktop app checks https://api.github.com/repos/T2112/lidarr-soulseek/releases/latest in the background. Help → Check for updates runs the same check and says when this copy is already current.
- A newer release opens a dialog with the version and release notes. Update now downloads `LidarrSoulseek-Setup-<version>.exe`, checks the file size and the published SHA-256, stops the worker, and runs a silent upgrade. The installer starts the app again. Later asks next time. Skip this version is remembered.
- Settings includes "Check for updates when the app opens", on by default. A copy started from source reports the new version and opens the release page instead of running the installer.
- The window title, the header, and Help → About show the current version.

## [1.3.0] — 2026-10-10

Desktop app and Windows installer.

### Added

- `LidarrSoulseek.exe` with a Status tab and a Wanted tab. The Status tab shows the same live transfers, cancel actions, and recent-history size choices as the page on port 8787, plus Start, Pause, Stop, and Skip.
- Pause holds the current download and the saved place in line. Resume continues it. Skip drops the item in progress and moves to the next one. Stop ends the run and keeps the database, wanted checkboxes, and artist place.
- Wanted tab: Sync loads Lidarr's wanted/missing list into memory. Every artist, album, and song has a checkbox. Select all follows the current view. Views are Everything, Incomplete artists, Incomplete albums, and Incomplete songs. Unchecked rows are stored in `state.sqlite3` and are the only ones the worker searches. A fresh install with no saved choices still searches everything.
- First-run setup window for the Lidarr URL, API key, Soulseek username and password, and folders. Settings in the app writes `config.toml`.
- Inno Setup installer (`scripts/build_windows.ps1`) with a Start Menu shortcut. The `Windows installer` workflow builds it. A `v<version>` tag, or a manual run of that workflow on `main`, publishes `LidarrSoulseek-Setup-<version>.exe` on the GitHub Release. Pull requests only upload a workflow artifact.

### Changed

- The status snapshot honors the recent-history limit, and completed downloads are kept up to 250 instead of 50.

## [1.2.0] — 2026-10-09

Big-list pass so a huge Lidarr wanted list spends less time building and more time downloading.

### Added

- `artist_cooldown_days` (default 7). After one visit, that artist is skipped for a week.
- `max_missing_pages` (default 20). Each cycle reads only that many Lidarr wanted/missing pages (page size 250). The next cycle continues, then wraps to page 1.

### Changed

- One artist per cycle. The worker no longer stays on the same artist until every album is done.
- Wanted-list scan no longer fetches every album's tracks. Partial-track fill is limited to the focused artist.
- Artist focus still walks A–Z, skipping anyone on cooldown.

### Upgrade

1. Stop the worker (Ctrl+C, or stop the scheduled task).
2. Copy `worker.py`, `state.py`, `config_loader.py`, `lidarr_client.py`, and `check.py` over your install. Keep `config.toml`.
3. Add under `[search]`:

```toml
artist_cooldown_days = 7
max_missing_pages = 20
```

4. Start one copy only. Ports 2234 and 2235 cannot be shared.

## [1.1.0] — 2026-09-24

First feature release after the initial Windows package.

### Added

- Local status page at `http://127.0.0.1:8787` with live transfers, cancel buttons, and the last 10 completed downloads.
- Track-level Soulseek search for albums that already have some files in Lidarr (`fill_missing_tracks`).
- Artist focus mode so the worker finishes one artist before hopping (`focus_one_artist`).
- Alphabetical artist order when picking work.
- Concurrent album searches (`concurrent_albums`).
- Incremental FLAC/WAV → MP3 conversion as each file finishes, not after the whole album.
- Incomplete-folder cleanup on failed or cancelled downloads (`clean_incomplete_on_fail`).
- Age sweep of leftover Incomplete files (`incomplete_max_age_hours`, default 12).
- After a successful import, ask Lidarr to **RenameFiles** for that artist so tracks move into the library naming scheme.
- Quiet aioslsk peer-connect warnings so the log is readable.

### Changed

- Full-album Soulseek grabs only run when Lidarr has **zero** files for that album. Partial albums use track fill instead of re-downloading the folder.
- Lidarr wanted/missing is paged until empty instead of stopping at the first 250 records.
- SQLite state is safe across the status-page thread and the worker thread.
- Preferred extension order and conversion settings are documented in `config.example.toml`.

### Fixed

- Duplicate TOML keys no longer sneak into the example config.
- Status page no longer crashes with `SQLite objects created in a thread can only be used in that same thread`.
- Failed downloads no longer pile up in Incomplete for days.

### Upgrade

1. Stop the scheduled task.
2. Copy the new `.py` files over your install. Keep your existing `config.toml`.
3. Add any new keys you want from `config.example.toml` (they have safe defaults if omitted).
4. Start the task again.

## [1.0.0] — 2026-08-29

Initial public package: Windows-native Lidarr + aioslsk worker, no Docker, no slskd.

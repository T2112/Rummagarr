# Rummagarr

Rummagarr is a Windows desktop app that fills Lidarr's missing albums and tracks from Soulseek.

[![Release](https://img.shields.io/github/v/release/T2112/Rummagarr)](https://github.com/T2112/Rummagarr/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/T2112/Rummagarr/total)](https://github.com/T2112/Rummagarr/releases)
[![License: personal use](https://img.shields.io/badge/license-personal%20use-blue)](LICENSE.txt)
[![CI](https://img.shields.io/github/actions/workflow/status/T2112/Rummagarr/windows-installer.yml?branch=main&label=CI)](https://github.com/T2112/Rummagarr/actions/workflows/windows-installer.yml)

**Version 1.21.3.** The public repository is [T2112/Rummagarr](https://github.com/T2112/Rummagarr).

**Names.** Rummagarr is the product. This repository was formerly T2112/lidarr-soulseek (old URLs redirect). The sister project Shellmason lives at [T2112/Shellmason](https://github.com/T2112/Shellmason) (formerly ps-gui-builder).

[Sponsor Rummagarr](https://github.com/sponsors/T2112) · [Latest release](https://github.com/T2112/Rummagarr/releases/latest) · [Issues](https://github.com/T2112/Rummagarr/issues)

## What it is

Rummagarr runs on Windows next to a Lidarr you already have. It searches Soulseek for the albums and tracks Lidarr still wants, downloads the files, and asks Lidarr to import and rename them. It does not use Docker or slskd.

## Key features

- Soulseek search for Lidarr's missing albums and tracks, then the download.
- Optional FLAC/WAV to MP3 through ffmpeg before Lidarr imports the files.
- A Wanted list saved on this PC, with search order, Sync, and a per-row search.
- Search, Browse, and Messages on the same Soulseek login as the worker.
- Download all missing and long queues, with a progress count and Cancel.
- Lidarr import after each album, after each artist, on a timer, or left manual. A slow import shows Waiting on Lidarr import (3/10 min), then the next artist continues. That row has Retry import and Skip.
- A user who asks for a human check, or whose upload is refused or sits queued with no progress, is held. The file is tried from another user. Rummagarr does not answer the private message. Status shows the user and the message. Settings can turn this off.
- Optional bridge: Lidarr searches a local Torznab indexer and grabs through a qBittorrent-compatible API. The standalone worker still runs with the bridge off.
- Help → Check for updates installs a newer release. Sharing limits, favorite-user suggestions, and an optional local crash bundle are included.

## Screenshots

![Status](docs/status.png)

![Wanted](docs/wanted.png)

![Settings](docs/settings.png)

A demo GIF of Status, then Wanted, then Search is not in this repository yet.

## Download and install

Download `Rummagarr-Setup-<version>.exe` from the [latest release](https://github.com/T2112/Rummagarr/releases/latest). No GitHub account is required. The installer adds a Start Menu shortcut and a desktop shortcut, both named Rummagarr. An older install is upgraded in place. An install that already lives in `%LOCALAPPDATA%\Programs\Lidarr Soulseek` stays in that folder. The installer id is unchanged, and `UsePreviousAppDir` keeps the existing program folder.

### Windows SmartScreen

Windows may say “Windows protected your PC” because the installer is not signed with a paid certificate. Click **More info**, then **Run anyway**.

If the file is blocked, unblock it in PowerShell from the folder that contains the installer:

```powershell
Unblock-File .\Rummagarr-Setup-<version>.exe
```

### Security and updates

Help → Check for updates installs a newer release only after the download matches the SHA-256 file on that same GitHub release (`Rummagarr-Setup-<version>.exe.sha256`). The update fails closed. If the checksum is missing, cannot be fetched, cannot be parsed, or does not match, Rummagarr stops. It does not install the file or start it. It deletes the download and shows an error that the update was blocked because it could not be verified, with a link to the [releases page](https://github.com/T2112/Rummagarr/releases/latest) for a manual download.

That checksum comes from the same GitHub release as the installer. It shows the download is intact. It does not show who made the installer. The installer is not code-signed. Copies on 1.20.0 and earlier still run the old updater. The checksum check starts working only after they install 1.21.0. Version 1.21.1 does not change that check.

### Silent install

The in-app updater runs the installer with:

```text
Rummagarr-Setup-<version>.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP- /CLOSEAPPLICATIONS /FORCECLOSEAPPLICATIONS /NORESTARTAPPLICATIONS
```

| Switch | What it does |
|---|---|
| `/SILENT` | Hides the wizard and shows the progress window. |
| `/VERYSILENT` | Hides the wizard and the progress window. The updater uses this. |
| `/SUPPRESSMSGBOXES` | Answers Inno Setup's own questions with the default. It does not hide a message box drawn by the installer's script. |
| `/NORESTART` | Does not reboot the PC. |
| `/SP-` | Skips the "This will install Rummagarr" prompt. |
| `/CLOSEAPPLICATIONS` | Closes programs that have files the installer needs to replace. |
| `/FORCECLOSEAPPLICATIONS` | Closes those programs without asking, including during a silent install. |
| `/NORESTARTAPPLICATIONS` | Does not start a second copy of the program Inno just closed. The installer's silent run entry starts Rummagarr once. |
| `/MERGETASKS=firewall` | Selects the firewall task for this run. |
| `/MERGETASKS=!firewall` | Skips the firewall task for this run. |

A silent install while Rummagarr is open does not cancel. `/SUPPRESSMSGBOXES` would answer "Setup has detected that Rummagarr is currently running" with Cancel, and Setup would exit with code 1. A silent install skips that check. `CloseApplications=force` closes the open program instead. Update now stops active downloads, exits the app, and starts the installer after this process is gone. The helper hashes the installer again and writes `%LOCALAPPDATA%\Rummagarr\update-helper.log`. If the installer does not start or exits with a code other than 0, the previous app is started again. The new version is started by the installer when the upgrade finishes. The next launch removes update files in the temp folder that are more than an hour old and are not still in use.

The firewall task is off until it is chosen. A previous choice is remembered on the next upgrade. Under `/SILENT` or `/VERYSILENT` the task does not show a message box. If it runs, an existing Windows Firewall rule is updated when this process is allowed to change the firewall, and left as it is when it is not. The install continues either way. An interactive install still asks before the Windows approval prompt. `/MERGETASKS=!firewall` is only needed when that task should be skipped on purpose.

## Tech stack

- Python and Tkinter on Windows
- Soulseek through [aioslsk](https://github.com/JurgenR/aioslsk)
- Lidarr's HTTP API
- SQLite on this PC
- PyInstaller and Inno Setup for the installer
- GitHub Actions (`.github/workflows/windows-installer.yml`) for tests and the Windows build

## Architecture

- `desktop_app.py` is the window. The worker searches, downloads, and talks to Lidarr.
- Config, the database, and `rummagarr.log` stay in `%LOCALAPPDATA%\Rummagarr`. A config that already names `lidarr-soulseek.log` keeps that file.
- Bridge mode (`lidarr_bridge.py`) serves Torznab and a qBittorrent 2.11.2-compatible API on this PC.
- The installed app updates itself from GitHub Releases on T2112/Rummagarr. The client follows a redirect if GitHub moves the repository. The installer runs only after its SHA-256 matches the checksum on that release.
- Pull requests and pushes to `main` run the tests and upload `Rummagarr-Setup-<version>.exe` as a workflow artifact. That artifact expires after 7 days. A `v<version>` tag creates a draft release, uploads that installer and `Rummagarr-Setup-<version>.exe.sha256`, downloads those draft assets, and publishes the release only after they match. If that tag is already published, the workflow leaves the live release alone and fails. Check for updates reads the latest published release, which does not include drafts.
- Cleanup artifacts (`.github/workflows/cleanup-artifacts.yml`) deletes workflow artifacts older than 7 days. A GitHub Release is a separate object, and that cleanup leaves it in place.

## Changelog and issues

- [CHANGELOG.md](CHANGELOG.md)
- [GitHub Issues](https://github.com/T2112/Rummagarr/issues)
- [Sponsor Rummagarr](https://github.com/sponsors/T2112)
- Portfolio, LinkedIn, and GitHub profile copy: [docs/showcase.md](docs/showcase.md)

## Set up Lidarr and Soulseek

1. Lidarr is already running. In Lidarr, open **Settings → General → Security** and copy the API key. On this PC the URL is usually `http://127.0.0.1:8686`. If Lidarr is on another computer, use the address this PC can reach, including a Tailscale address.
2. You need a Soulseek username and password. Close Nicotine+, the official Soulseek client, and slskd while Rummagarr is running. One login can only be online in one place.
3. Create an Incomplete folder and a Complete folder. The first window asks for the Lidarr URL, the API key, the Soulseek username and password, and those two folders. Click **Test Lidarr**, then **Save**. You do not edit `config.toml` by hand.
4. The sidebar opens on **Status**. **Start** begins searching. Open **Wanted** and click **Sync** to load missing music from Lidarr. Checked rows are the ones the worker searches.
5. Optional: `winget install Gyan.FFmpeg` if you want FLAC and WAV converted to MP3 before Lidarr imports them. Status says so when ffmpeg is missing.

## Using the app

**Start** begins searching. The line in the status card names the current search, wait, or download, and it says Idle only when nothing is selected. **Pause** holds the current work and resumes it later. **Stop** ends the run and keeps your place. **Skip** drops the album or song it is on and moves to the next one. **Auto-import to Lidarr after each artist** is off until you check it. When it is on, an empty download queue after an artist asks Lidarr to import and rename that artist's files. Settings → Behavior → Lidarr import can turn that off, import after each album, or import on a timer. A slow Lidarr import shows Waiting on Lidarr import (3/10 min) and then moves on. Retry import and Skip are on that artist's row.

**Wanted** opens the saved list immediately. **Sync** reads Lidarr and fills the list as each page arrives. **Artist** filters by name. Uncheck anything the worker should leave alone. The magnifying glass on a row opens **Search** for that artist, album, or song.

**Search** runs a query you type. Results are grouped by user. Download uses the same queue, conversion, and Lidarr import as an automatic grab, and it uses the login from **Start**.

**Settings → Behavior** edits formats, how long an artist is skipped, MP3 conversion, and the rest of the saved options. Dark is the default theme. Light applies immediately and is saved. The version is on the window title and under **Help → About**. **Help → About → Donate** opens the [GitHub Sponsors](https://github.com/sponsors/T2112) page.

The installed app checks GitHub Releases when it opens. **Help → Check for updates** runs that check immediately. Config, the database, and the log live in `%LOCALAPPDATA%\Rummagarr\`.

A custom Lidarr import list of about 1058 artists (as of 2026-12-08) is at  
https://raw.githubusercontent.com/T2112/Rummagarr/main/lists/lidarr-custom-list.json

## Contributing / ownership

`lists/lidarr-custom-list.json` is maintained by Thomas's home-lab automation. Everything else (code, this README, and releases) goes through normal pull requests.

## Help

Questions, bugs, and ideas go to [GitHub Issues](https://github.com/T2112/Rummagarr/issues). Include the app version from **Help → About**. For a crash, attach the zip from **Help → Open crash folder**.

## Sponsor

[Sponsor on GitHub](https://github.com/sponsors/T2112)

## Build the installer

On a Windows machine, from this folder:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1
```

That installs the Python dependencies and PyInstaller, freezes `desktop_app.py`, and compiles `packaging\Rummagarr.iss` with Inno Setup 6. If Inno Setup is not already installed, the script downloads it. The setup program is written to:

```text
dist\Rummagarr-Setup-1.11.0.exe
```

The same steps run in GitHub Actions (`.github/workflows/windows-installer.yml`) on `windows-latest`. Pull requests and pushes to `main` upload the installer as a workflow artifact. That artifact is kept for 7 days. Cleanup artifacts (`.github/workflows/cleanup-artifacts.yml`) runs every Monday at 06:15 UTC and deletes workflow artifacts older than 7 days. **Actions → Cleanup artifacts → Run workflow** starts it sooner. The `days` input defaults to 7. The job deletes workflow artifacts only. Releases, tags, caches, workflow runs, and logs stay in place.

To publish a public download, push a tag `v<version>` that matches the `VERSION` file (for example `v1.21.0`). That run of `.github/workflows/windows-installer.yml` (Actions name: Windows installer) creates a draft GitHub Release, attaches `Rummagarr-Setup-<version>.exe` and its `.sha256`, checks those draft files, and publishes the release only after they match. The release notes are the matching section of `CHANGELOG.md`, followed by the install instructions. The release stays a draft if that section is missing or the checksum does not match. You can also publish the version already in `VERSION` without making the tag yourself: **Actions → Windows installer → Run workflow**, and choose the `main` branch. Merging to `main` runs the tests and uploads the installer artifact. It does not publish a release. If that tag is already a published release, the workflow leaves it alone and the job fails.

This cannot be cross-compiled from Linux. PyInstaller builds for the OS it runs on, and Inno Setup is a Windows program. Push the branch and let that workflow produce the `.exe`.

`python main.py` still runs the worker without the window, for the original script install below.

## Recent changes

Version 1.21.3 closes even when a share scan is already walking a large library. The scan threads are not joined when the process exits. If the app is still running after the helper's 60 second wait, the helper log says `app still running after 60s, continuing`. A missing installer checksum is logged and the previous app is started again. The SHA-256 check still fails closed.

Version 1.21.2 closes promptly. A share scan no longer keeps the process alive after the window closes, so an update helper waiting 60 seconds sees the app exit before it starts the installer. If the helper is pointed at a folder or a missing file, the log says that in plain language and does not start the installer. The SHA-256 check is unchanged.

Version 1.21.1 fixes a silent upgrade that exited with code 1 while Rummagarr was open. Update now stops active downloads, leaves or deletes partial files on purpose, and exits before the installer starts. The installer closes an open copy instead of cancelling. The firewall task does not show a message box during a silent install. An existing firewall rule is updated or left as it is. Check for updates logs the current version, the latest version, and whether the app is up to date, an update is available, or the check failed. The SHA-256 check is unchanged. An existing install stays in `%LOCALAPPDATA%\Programs\Lidarr Soulseek`.

Version 1.21.0 checks the installer checksum before an update. A missing or wrong `.sha256` stops the update, and the file is hashed again right before it starts. Downloads are taken only from GitHub over HTTPS. The installer is not code-signed. The checksum shows the download is intact, not who made it. Copies on 1.20.0 and earlier still have the old updater until they install 1.21.0. A worker that was running is started again if the update does not launch.

Version 1.20.0 holds a Soulseek user who asks for a human check, or whose upload is refused or sits queued with no bytes. Their files are tried from another user. Rummagarr does not answer the message. Status shows who is held and what they wrote. Release, or the hold timer, searches their albums and tracks again. Settings → Behavior → Skip users who need a reply turns this off.

Version 1.19.1 sets how often finished artists are imported: off (manual), after each album, after each artist, or on a timer. One slow Lidarr import no longer holds the worker. Status shows Waiting on Lidarr import (3/10 min), with Retry import and Skip.

Older notes are in [CHANGELOG.md](CHANGELOG.md).

## Requirements

- Windows 10 or 11
- Lidarr already running on this PC
- A Soulseek account
- Python 3.11+ from https://www.python.org/downloads/  
  Tick **Add python.exe to PATH**
- ffmpeg (`winget install Gyan.FFmpeg`) if you want FLAC converted to MP3

## Script install

The Windows installer above is the download most people want. These steps run the Python scripts from a checkout.

1. Unzip this folder somewhere permanent, for example `C:\Tools\rummagarr`.  
   A network drive like `Z:` works but PowerShell may block scripts there.
2. Open PowerShell **in this folder**:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\install.ps1
```

3. Edit `config.toml`. Every text value stays in double quotes.

```toml
[lidarr]
url = "http://127.0.0.1:8686"
api_key = "your_lidarr_api_key"
scan_path = "D:\\Media\\Incoming\\Soulseek"

[soulseek]
username = "your_soulseek_user"
password = "your_soulseek_password"
```

Lidarr API key: **Settings → General → Security**.

Windows paths use doubled backslashes: `"D:\\Music\\Complete"`.

Create the Incomplete and Complete folders before the first run.

4. Confirm Lidarr:

```powershell
.\.venv\Scripts\python.exe check.py
```

You want `Lidarr OK` and a list of missing albums.

5. Open listen ports. PowerShell **as Administrator**:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\open-firewall.ps1
```

The script opens Soulseek TCP `2234` and `2235`, and the Lidarr bridge port (`8788` unless `[bridge]` in config says otherwise). It still runs when `config.toml` is missing. The installed app keeps that file in `%LOCALAPPDATA%\Rummagarr`, and the script reads it there. The installer can add the same rules at the end of setup. A silent install does not show a message box for that task. An existing rule is updated when Windows allows it, and left unchanged when it does not. Settings → Bridge → Allow in Windows Firewall opens the bridge port from the app. Lidarr on another machine needs this PC's Tailscale address, not `127.0.0.1`.

Forward TCP `2234` and `2235` on the router to this PC. Tailscale does not need those router forwards for the bridge.

6. Test in the foreground:

```powershell
.\.venv\Scripts\python.exe main.py
```

While it runs, open **http://127.0.0.1:8787** for a live download list and Cancel buttons.

Stop with Ctrl+C.

7. Run in the background at logon:

```powershell
.\register-task.ps1
```

If PowerShell says the script is not digitally signed (common on `Z:`):

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\register-task.ps1
```

## Lidarr so files land in the library

The worker drops finished albums in Complete and calls `DownloadedAlbumsScan` with **Move**, then `RenameFiles`.

In Lidarr:

- **Settings → Media Management → Rename Tracks** = On
- Track naming should include an album folder, for example  
  `{Album Title} ({Release Year})/{track:00} {Track Title}`
- Artist **Root Folder** must be the real library, not Complete
- **Settings → Download Clients → Completed Download Handling** = Enable

## What working looks like

Log file: `rummagarr.log` (a config that still names `lidarr-soulseek.log` keeps writing that file)

```
Lidarr OK
Logged in to Soulseek as YourUser
Searching: artist album
Picked someuser :: folder
Download progress 4/12 complete
Converting track.flac -> MP3 320k
Asked Lidarr to import ...
Asked Lidarr to rename files for artist id ...
Deleted source file ...
```

Peer `ConnectToPeer` / `failed connect on user request` lines are other clients failing to reach you. They are not job failures. Recent builds hide most of that noise.

`connection is closing / closed` on FileSearch means the Soulseek session dropped. Close Nicotine+ / official Soulseek / slskd if they use the same username. Wait 10–15 minutes after a lot of reconnects, then start the task again.

## Config notes

| Setting | Meaning |
|---|---|
| `preferred_extensions = ["flac", "wav", "mp3"]` | Search order. Put `flac` first to prefer lossless, then convert |
| `convert_to_mp3 = true` | Encode lossless to 320 kbps MP3 before Lidarr import |
| `fill_missing_tracks = true` | After albums, search individual missing tracks |
| `focus_one_artist = true` | One artist per visit, A–Z |
| `artist_cooldown_days = 7` | After a visit, skip that artist for this many days. Separate from the short wait between artists |
| `cycle_seconds = 300` | Wait before the next ready artist. `0` starts them immediately |
| `max_missing_pages = 20` | Lidarr wanted/missing pages per cycle (250 albums each) |
| `concurrent_albums = 3` | How many full albums to work at once |
| `delete_sources_after_import = true` | Delete original FLAC/WAV after Lidarr is told to import |
| `clean_incomplete_on_fail = true` | Delete leftovers when a download fails |
| `incomplete_max_age_hours = 12` | Sweep old Incomplete files each cycle (`0` disables) |
| `share_dir` | Optional folder to share. Extra folders are `share_dirs` under `[sharing]`. Leave empty to share nothing. The worker scans after login |

Lidarr does not need a download client for this. The album quality profile must allow MP3.

Use only one Soulseek client on this account while the worker runs.

## Daily commands

```powershell
Get-Content .\rummagarr.log -Wait -Tail 30
Get-ScheduledTask -TaskName RummagarrWorker
Stop-ScheduledTask -TaskName RummagarrWorker
Start-ScheduledTask -TaskName RummagarrWorker
```

Uninstall the logon task:

```powershell
.\uninstall.ps1
```

## Legal

This worker is provided as-is for personal use.

Only download music you have the rights to. Soulseek is a peer-to-peer network, and you are responsible for what you download and what you share.

Rummagarr uses aioslsk (GPL-3.0-or-later). If you distribute this package together with aioslsk, the combined work is subject to the GPL-3.0. See https://github.com/JurgenR/aioslsk and [LICENSE.txt](LICENSE.txt).

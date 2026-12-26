# Game Tracker

One place for your **Steam, Epic, Ubisoft and Xbox** games across all your devices, compared against your
**Steam wishlist**. Steam is treated as the primary launcher.

A single Python file (standard library only, Python 3.8+) that runs a small web page on your own PC at
`http://127.0.0.1:8765`. Several PCs, laptops and a Steam Deck can share one library by keeping the data on a
network drive.

## Features

- **Library**: every game once, with a badge per launcher you own it on, which device(s) it is installed on,
  Steam playtime and last played. Filters for *Not on Steam*, *On 2+ launchers*, *Installed*, *Never played*,
  *Imported* and per device. Click a badge to launch the game through that launcher.
- **Wishlist**: your Steam wishlist with current prices and discounts, flagging games you already own on
  Epic, Ubisoft or Xbox so you don't buy them twice. The *On sale* view is split into **Games**, **DLC** and
  **Other** (soundtracks, software), and each DLC shows its base game and whether you own that on Steam.
- **Achievements**: Steam achievement progress per game (with a 🏆 at 100%), and for games you own only on
  Epic, Ubisoft or Xbox, how many achievements the Steam version has. Loaded in the background; later syncs only
  refetch games you played since the last check.
- **Insights**: duplicates across launchers or devices, wishlist games you already own, wishlist games and DLC
  on sale that you don't own anywhere, achievement totals, games closest to 100%, Steam backlog and most played.
- **Name matching** ignores editions: *DOOM Eternal Deluxe Edition* on Epic is the same game as *DOOM Eternal*
  on Steam.
- **Artwork** for every game (Steam store art looked up by exact title, Epic art as fallback), cached in
  `image_cache/` and refreshed weekly.

## Where the data comes from

| Launcher | Owned games | Installed on this device |
|---|---|---|
| Steam | Steam Web API (free key) | Steam library folders |
| Steam wishlist | Steam API, with prices for your country, split into games / DLC | |
| Steam achievements | Steam API (needs *Game details* set to Public) | |
| Epic | *Connect Epic account* (unofficial, same login flow as Legendary/Heroic), Legendary or Heroic | Classic launcher manifests and the new launcher (2026) install log, Legendary/Heroic |
| Ubisoft | Import a list (one title per line, CSV or JSON) | Ubisoft Connect (Windows registry) |
| Xbox | OpenXBL play history (optional free key from xbl.io) | `XboxGames` folders on any drive |

## Getting started

1. Install Python from [python.org](https://www.python.org) (tick *Add python.exe to PATH*).
2. Put the files in a folder, for example on a network drive (`Z:\GameTracker` or `\\NAS\games`).
3. Windows: double-click **`Start Game Tracker.bat`**. Linux / Steam Deck: `bash start_game_tracker.sh`.
4. In **Settings & Sync**:
   - add a [Steam Web API key](https://steamcommunity.com/dev/apikey) and your Steam profile URL,
     and set Steam privacy *Game details* to **Public**;
   - give this device a name and click **Scan**;
   - optionally connect your Epic account and add an OpenXBL key;
   - click **Sync all**.

### Several devices

Run the same `game_tracker.py` on every device and point them all at the same data folder (the folder the
script is in, or the *Shared data folder* setting). Writes are coordinated with a lock file, and each device
reloads the latest data before changing anything, so devices can sync at the same time.

Per-device settings (device name, data folder, Epic login) are stored locally in
`%APPDATA%\GameTracker\config.json` (Windows) or `~/.config/game-tracker/config.json`, never on the share.

To keep each PC's installed games up to date automatically, run **`Schedule device report.bat`** once on that PC
(it runs `game_tracker.py --report` at logon and every 6 hours). To switch that off again, run
**`Remove device report schedule.bat`**.

On a Steam Deck the network share must be mounted as a normal folder (not just opened in the file browser).

## Files

| File | Purpose |
|---|---|
| `game_tracker.py` | The app (web UI, syncs, scans) |
| `Start Game Tracker.bat` | Windows launcher (also works from a `\\NAS\...` path) |
| `Schedule device report.bat` | Creates Windows scheduled tasks for automatic device scans |
| `Remove device report schedule.bat` | Removes those scheduled tasks again |
| `start_game_tracker.sh` | Linux / Steam Deck launcher |
| `game_tracker_data.json` | Your shared library data, created on first run (**not** in this repository) |
| `image_cache/` | Cached artwork, created on first run (**not** in this repository) |

## Privacy and security

- The web page only listens on `127.0.0.1` and rejects requests from other websites.
- Your Steam and OpenXBL keys are stored in `game_tracker_data.json`. Keep that file and the share private;
  it is excluded from git by `.gitignore`.
- The Epic login is unofficial and may stop working if Epic changes its service.

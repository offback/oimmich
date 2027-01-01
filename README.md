<p align="center"><img src="docs/logo.png" width="112" alt="oimmich"></p>

# oimmich for Omarchy

Turn your idle Omarchy desktop into a slideshow from your Immich library. Show
all your photos or pick albums, people and dates. Each screen shows the same
photo, fitted to that display with a blurred background instead of black bars.
You can turn off the slow zoom or add a clock, date and photo caption.

[Quick start](#quick-start) · [Upgrade](#upgrade) · [Configuration](#configuration) · [Troubleshooting](#troubleshooting) · [Release notes](https://github.com/offback/oimmich/releases/latest)

**This is a screensaver, not a lock screen.** Keep Omarchy’s session lock enabled.

| Portrait | Landscape |
| --- | --- |
| ![portrait](docs/screenshot-portrait.jpg) | ![landscape](docs/screenshot-landscape.jpg) |

Both are real renders from the plugin at 1920×1080 — the portrait shows the
blurred side fill, the 16:9 photo covers the screen with nothing to fill.

## Requirements

- Omarchy on Hyprland 0.56 or newer (needs the Quickshell shell, `omarchy.idle`,
  and Lua-configured Hyprland).
- `curl` **8.4+**, `jq`, `lua`, `python3` (for download redirects) and `flock` (from `util-linux`) on `PATH`. The helper
  uses `flock` to keep account switches and cache writes from overlapping. curl 8.4+ enforces a byte limit even for chunked responses with no `Content-Length`.
- An Immich server you can reach over HTTP(S), and an API key.

## What it runs

The plugin is QML inside the Omarchy shell: no second Quickshell, no daemon, no
root, nothing listening on a port. Every child process is short-lived and runs
with your own user permissions.

| Command | Why |
| --- | --- |
| `bash scripts/immich.sh …` | The only thing that talks to Immich: `curl` requests, a `jq` pipeline, and reads/writes under `cache.dir`. |
| `lua scripts/config-to-json.lua` | Reads your config and prints the merged JSON. |
| `stat -Lc '%y:%z:%i:%s'` | Checks the config and key every 1.5 seconds for edits and file replacements. |
| `omarchy-shell lock isLocked` | Every 2 s while the photos are up, so the slideshow stops when the session locks. |

`immich.sh` uses `curl` for HTTP and `jq` for JSON, plus coreutils (`mkdir`,
`mv`, `find`, `du`, `stat`, `touch`, `sha256sum`, `date`). It stores photos and metadata in
`cache.dir`, uses temporary files during requests, and reads the API key from `server.api_key_file` (`0600`) to send
it as an `x-api-key` header to `server.url` and nowhere else. A download
can follow a relative redirect, but the scheme, hostname and port must match
the configured server. External storage redirects and URLs containing user
credentials are refused. API responses are capped at 8 MiB and each asset
transfer at 64 MiB during download (including redirects and responses without
`Content-Length`); an oversized partial download is discarded. Use HTTPS with
certificate verification enabled; HTTP sends both the key and your photos in
clear text.

The key also never appears on a command line, where `/proc` would show it: it is
handed to `curl` in a `0600` config file that is removed when the run exits. And
everything `cache.dir` holds is `0700`/`0600` regardless of your umask — those are
your photos, not the machine's.

One thing worth knowing: **`config.lua` is executed, not parsed.**
`config-to-json.lua` calls `dofile` on it, so it can run any Lua, `os.execute`
included. That is deliberate — it is your own file in your own home, and it
lets a config compute values — but a config copied from the internet is a
program, not a document.

## Quick start

1. Add the plugin:

```bash
omarchy plugin add https://github.com/offback/oimmich.git --enable
```

2. Create an Immich API key with `asset.read`, `asset.view`, and `album.read`
   permissions (see [optional permissions](#manual-setup-and-api-key-permissions)).
   Store it in a private file, not in `config.lua`:

```bash
install -d -m 700 ~/.config/omarchy/oimmich
touch ~/.config/omarchy/oimmich/api-key
chmod 600 ~/.config/omarchy/oimmich/api-key
omarchy-launch-editor ~/.config/omarchy/oimmich/api-key
```

3. Paste the key into the file, save it and close the editor. Run the menu below.
   On first launch, choose **1) server url**, enter the full HTTPS address, then
   choose **4) test the connection**. Return to the main menu and choose
   **7) idle + lock screen** to set both timers and disable the stock screensaver.
   Use **s) save** to save any remaining edits.

```bash
~/.config/omarchy/plugins/io.github.offback.oimmich/scripts/oimmich-config
```

4. Run the diagnostics, then wait for the idle timeout:

```bash
~/.config/omarchy/plugins/io.github.offback.oimmich/scripts/oimmich-config doctor
```

The tool never asks for or displays the key itself. Prefer to edit the files by
hand? Follow the manual setup below instead; neither route requires a daemon.

## Upgrade

```bash
omarchy plugin update io.github.offback.oimmich
~/.config/omarchy/plugins/io.github.offback.oimmich/scripts/oimmich-config doctor
```

Keep your existing `config.lua` and API key. If `doctor` flags the key file,
set its permissions to `0600` with `chmod 600 ~/.config/omarchy/oimmich/api-key`
(or substitute your custom key path). Check that `flock` and `python3` are on
`PATH`. See the [v1.0.0 release notes](https://github.com/offback/oimmich/releases/tag/v1.0.0)
for account switching, idle startup and download changes.

## Manual setup and API key permissions

**1. Add the plugin**

```bash
omarchy plugin add https://github.com/offback/oimmich.git --enable
```

That clones it into `~/.config/omarchy/plugins/io.github.offback.oimmich/`
and the shell mounts it. Change the id first if you forked this under a different
GitHub name: it appears in `manifest.json` and must match the folder name.

**2. Create the API key file**

In Immich: *Account Settings → API Keys → New API Key*, with these permissions:

| Permission | Needed for |
| --- | --- |
| `asset.read` | listing photos, timestamps, EXIF |
| `asset.view` | fetching the image files (thumbnails/previews) |
| `album.read` | listing albums, reading a chosen album |
| `person.read` | for the people picker and name lookups; not needed for UUIDs |
| `asset.download` | only if you set `sizing.quality = "fullsize"`: Immich answers a fullsize request with a redirect to the original file, and that is a different permission |

Nothing else: no admin scopes, no write/upload/delete. The key never goes in this
repo or in the config file — it lives in its own `0600` file:

```bash
install -d -m 700 ~/.config/omarchy/oimmich
touch ~/.config/omarchy/oimmich/api-key
chmod 600 ~/.config/omarchy/oimmich/api-key
omarchy-launch-editor ~/.config/omarchy/oimmich/api-key
```

Paste the key, save, done. (`read -rsp` works too if you prefer the terminal.)
The plugin refuses to use a key file whose permissions are not `0600`; if your
editor replaces the file and changes its mode, run
`chmod 600 ~/.config/omarchy/oimmich/api-key` before starting the slideshow.

**3. Set your server and idle timers**

Create `~/.config/omarchy/oimmich/config.lua` with the following contents,
replacing the example URL. See [config.example.lua](config.example.lua) for all options.

```lua
return {
  server = { url = "https://immich.example.com" },
  display = { idle_seconds = 60 },
}
```

In `~/.config/omarchy/shell.json`, set `idle.screensaver` to `0` to disable
Omarchy’s stock screensaver. Keep the other settings. Both timers count from
when you went idle. For photos after one minute and a lock ten minutes later,
set `idle.lock` to `660` (60 + 600), not `600`. The plugin stops when the session locks.

**4. Check it**

```bash
~/.config/omarchy/plugins/io.github.offback.oimmich/scripts/immich.sh check \
  ~/.config/omarchy/oimmich/config.lua
```

```
server  https://immich.example.com
version 3.4.0
albums  28  (album.read ok)
assets  readable  (asset.read ok)
images  157183 bytes for one preview  (asset.view ok)
```

With `sizing.quality = "fullsize"` the probe follows Immich's redirect rather
than treating it as a failure: the line then reads
`images  … bytes for one fullsize  (asset.view + asset.download ok)`. It is the
same download the slideshow performs, so a redirect that leaves `server.url`
(originals in object storage, a CDN) is refused here exactly as it is later, and
a key without `asset.download` is named as such instead of passing.

`scripts/oimmich-config doctor` runs the same check and adds the pieces around
it: the key file's mode and size, whether the stock screensaver is off, where the
cache is, and whether the plugin is installed at all.

Wait for the idle timeout, or preview immediately in a separate Quickshell process:

```bash
OIMMICH_FORCE_SHOW=1 quickshell -p ~/.config/omarchy/plugins/io.github.offback.oimmich
```

After the two-second input delay, press a key, click, scroll or move the pointer
to dismiss the photos. Stop the preview process with Ctrl+C in its terminal.

## Configuration

`~/.config/omarchy/oimmich/config.lua` — a short Lua file, because
Lua is already on every Omarchy box (Hyprland's own config is Lua here) and it
allows comments. **It hot-reloads on save: no restart, no reload command.** The
file's mtime is polled every 1.5s; a change is re-read and applied within a
couple of seconds, and while the slideshow is up the new timing, blur and
opacity take effect on the next frame.

### What changes on reload

- **Photos:** Editing `source.*` requests a new list without waiting for the
  hourly refresh. Large libraries can take time. A list refresh drops a visible
  photo if it no longer matches the selection.
- **Config errors:** The shell logs `oimmich config errors` and keeps the last
  valid settings. Fix the file and save again.
- **Account switches:** When the watcher notices a key rewrite, it clears both
  photo layers, captions and queued downloads before loading the replacement list.
  Even if the accounts share an asset ID, the old frame is not reused. The
  screen can briefly go blank. An empty library stops the slideshow.
- **Disk cache:** Each cache directory records its server URL, key fingerprint
  and image quality. A mismatch clears the stored list, images and captions.
  Workers check again under a lock before publishing network results, so late
  downloads cannot refill a different account’s cache. Changing `cache.dir`
  switches directories; it does not erase the old one.

Missing keys fall back to the defaults below; unknown keys, wrong types and
out-of-range values are reported on the shell console instead of breaking the
slideshow. `config.example.lua` in this repo is the same file with comments.

| Key | Default | Meaning |
| --- | --- | --- |
| `server.url` | `https://immich.example.com` | Your Immich server |
| `server.api_key_file` | `~/.config/omarchy/oimmich/api-key` | Path to the key file, `0600` |
| `server.verify_tls` | `true` | Keep enabled; disabling it prevents certificate checks |
| `source.albums` | `{}` (whole library) | Album names or UUIDs |
| `source.people` | `{}` (everyone) | Person names or UUIDs: only photos those faces appear in |
| `source.mode` | `shuffle` | How the list itself is ordered: `newest`, `oldest`, or `shuffle` (leave it as the server returns it). Only visible with `display.order = "sequential"` — the default shuffle throws this order away, see *Order* below |
| `source.stills_only` | `true` | Skip videos and live-photo motion |
| `source.from` / `.to` | `nil` | ISO date range, e.g. `"2024-01-01"` |
| `display.idle_seconds` | `150` | Idle time before the slideshow starts; `0` disables |
| `display.seconds_per_photo` | `30` | How long each photo stays |
| `display.crossfade_ms` | `1200` | Crossfade duration |
| `display.ken_burns` | `true` | Slow zoom in eight steps per second to reduce idle GPU work |
| `display.order` | `shuffle` | `sequential` keeps the order `source.mode` chose; `shuffle` randomises it |
| `display.prefetch` | `3` | Photos downloaded ahead of the one on screen |
| `sizing.quality` | `preview` | `preview` (~1440px) or `fullsize` (4K panels; needs `asset.download`, Immich redirects fullsize to the original). Changing it clears the cache once — a cached preview cannot stand in for an original |
| `sizing.fill` | `blur` | What fills the uncovered space: `blur`, `black`, `solid` |
| `sizing.blur_strength` | `0.8` | `0`–`1.5` |
| `sizing.darken` | `0.12` | How much the blurred fill is dimmed, `0`–`0.9` |
| `overlay.clock` / `.date` / `.caption` | `false` | Text over the photo: time, weekday+date, and the photo's own date and place |
| `overlay.position` | `bottom-left` | `bottom-left`, `bottom-right`, `top-left`, `top-right` |
| `cache.dir` | `~/.cache/oimmich` | Image + manifest cache |
| `cache.max_gb` | `2` | Cache size cap, evicted oldest-first. Eviction runs at startup, then every six hours |
| `cache.refresh_minutes` | `60` | How often the photo list is refreshed. A change to `source.*` still requests a rebuild on save |

### Order: newest first, or random

Two keys, and they only work together:

```lua
source = { mode = "newest" },        -- order the list when it is built
display = { order = "sequential" },  -- walk that list in order
```

`source.mode` sorts the list as it is read from Immich (`newest`, `oldest`, or
`shuffle` for whatever order the server returns). `display.order` decides what
the slideshow does with the list: `sequential` walks it in that order, `shuffle`
randomises it. Both default to `shuffle`, so an ordinary setup is random.

**Setting `source.mode` alone changes nothing you can see**, because the queue is
shuffled after the list is sorted. Set both, as above, or leave both.

### Only the photos of certain people

Immich already knows the faces, so the plugin can ask for just those photos:

```lua
source = {
  people = {"<person-uuid>", "<person-uuid>"},
}
```

Open the person in Immich and copy the UUID from the address bar
(`…/people/<uuid>`) — that is the whole setup, and it works with the key's
existing permissions. **Names work too** (`people = {"Haylie"}`), but a name has
to be looked up in `/api/people`, so the key also needs `person.read`; without
it the plugin stops with a message saying so rather than silently matching
nobody. Names are compared trimmed and case-insensitively, because Immich keeps
labels as typed (`"Aunt Arlene "`), and two clusters can share a name — every
match is taken, like albums. Several people are a union (photos with any of
them), and setting `albums` as well narrows it further: those albums, of those
people.

`immich.sh check` verifies each person and says `no photos - check this UUID`
when one matches nothing — worth running after pasting UUIDs, because the search
API answers an unknown (but well-formed) UUID with an empty result rather than
an error.

See the [manual setup](#manual-setup-and-api-key-permissions) for a minimal `config.lua`.

## Configure from a terminal

`scripts/oimmich-config` edits the same `config.lua` from a menu, fills in albums
and people from your own server, and writes the idle/lock pair in
`~/.config/omarchy/shell.json` — the one timing that is not in the plugin's
config. It is optional: hand-editing works exactly as before, and a config the
tool wrote is still a plain readable file.

```bash
# once per machine, from the plugin's own copy
~/.config/omarchy/plugins/io.github.offback.oimmich/scripts/oimmich-config link
oimmich-config
```

`omarchy plugin update` only fast-forwards the checkout — it never runs code, and
a plugin manifest has nowhere to declare an install step — so that link is a
one-time, per-machine thing, not something an update can deploy. `doctor` reports
whether it exists.

| Command | What it does |
| --- | --- |
| `oimmich-config` | the menu: server, photos, timing, look, overlay, cache, idle + lock |
| `oimmich-config doctor` | config, key file (mode and size), server and permissions, plugin, stock screensaver, cache — in one page |
| `oimmich-config albums` / `people` | the list the pickers use; `--json` for scripts |
| `oimmich-config set display.idle_seconds=60 source.mode=newest display.order=sequential` | write settings without the menu |
| `oimmich-config get source.albums` | print one effective value |
| `oimmich-config timing --idle 60 --lock-after 10` | photos after 60s idle, screen locks at 660s |
| `oimmich-config cache --clear` / `--prune` | Clear the cache or evict the oldest files down to the size limit |
| `oimmich-config link [--dir D]` | symlink this command into `~/.local/bin` (or `D`) |
| `oimmich-config uninstall [--purge]` | remove the plugin, restore the stock screensaver |

On a fresh install the **server** menu opens first. On an existing setup select
**1) server**. Enter the complete URL, such as `https://photos.example.com`,
to avoid guessing the scheme. A bare hostname defaults to HTTPS, but a host with
a port, `localhost` or a bare IP defaults to HTTP. **4) test the connection**
checks the current menu settings before you save them.

The pickers use `fzf` when it is installed and a numbered list otherwise
(`OIMMICH_NO_FZF=1` forces the numbered one). Either way the menu shows what is
selected by name **and** UUID — a UUID on its own tells nobody which album it is.

Two things it will not do. It never asks for, prints or changes the API key —
that file is yours and `immich.sh`'s, and `doctor` only reports its mode and
size. And it never talks to Immich itself: the album and person lists come from
`immich.sh albums` / `people`, through the same key file the slideshow uses.
`doctor` also compares the server's version with the newest Immich release, which
is the tool's only outbound request to anything but your server: a plain GET to
`api.github.com`, cached for a day, carrying no local data, and off with
`OIMMICH_NO_NET=1`. It says nothing when it cannot check.

Writing is careful by design. The new config is validated by the plugin's own
loader before it is written, so the tool cannot produce a config the plugin would
refuse; the previous file is kept as `config.lua.<timestamp>.bak`; and when the
file was not written by the tool, the menu shows a diff before replacing it.
`shell.json` is backed up and rewritten atomically with only the two idle keys
touched, then read back to prove the change took.

## How it works

```
manifest.json            plugin manifest, validated by `omarchy plugin validate`
Service.qml              idle trigger, queue, prefetch, maintenance timers, overlays
components/Slide.qml     one photo: blurred crop fill + fitted overlay
components/Crossfade.qml two Slides, cross-dissolved, old one freed after
components/Overlay.qml   clock, date and the photo's own caption in a corner
scripts/config-to-json.lua  config.lua -> merged, validated JSON (Lua, no deps)
scripts/immich.sh        the only thing that talks to Immich (curl + jq)
scripts/oimmich-config   optional terminal tool: menu, doctor, albums/people, idle+lock
tests/                   behaviour tests against a fake Immich (see tests/README.md)
config.example.lua       documented config
preview.qml / shell.qml  development harness only, not loaded by the shell
```

Two constraints shaped this design:

- The shell has no HTTP client and QML's `Image` cannot send request headers, so
  every authenticated fetch happens in `scripts/immich.sh` and the UI only reads
  local files from the cache.
- Plugins run inside the shell's single Quickshell process, so nothing blocks:
  fetches are short-lived child processes, downloads are prefetched, and a
  malformed config leaves the last good one running.

Rendering is two stacked `Image`s — `PreserveAspectCrop` blurred underneath,
`PreserveAspectFit` on top — with `MultiEffect` doing the blur. A 50-megapixel
photo is decoded at screen size, not native size.

## Uninstall

```bash
~/.config/omarchy/plugins/io.github.offback.oimmich/scripts/oimmich-config uninstall
```

Confirm to remove the plugin and restore the stock screensaver to 150 seconds.
Your cache, configuration and API key are kept by default. Add `--purge` only
if you also want to remove the cache and configuration directory, including
any key stored there. Revoke an unused key in Immich separately.

## Troubleshooting

| Symptom | Cause | What to do |
| --- | --- | --- |
| Key file permissions error | The helper requires exactly `0600` | Run `chmod 600` on the configured key file, then run `doctor` again. |
| Photo list loads, every preview returns 403 | Missing `asset.view` | Grant `asset.view` and run `doctor`. |
| `check` fails at the albums line | Missing `album.read` or an invalid key | Check the key and its permissions in Immich. |
| `check` prints `no photos - check this UUID` for a person | that UUID matches nothing, or every photo of that person is a video | copy the UUID again from the person's page in Immich (`…/people/<uuid>`) |
| `cannot list people: names in source.people need person.read` | a name was used and the key cannot read `/api/people` | use the person's UUID instead, or add `person.read` to the key |
| `person not found: <name>` | the name in `source.people` matches no named person (unnamed face clusters have no name) | use the UUID |
| `download failed for <id> (http 403) - fullsize needs asset.download on the key` | `sizing.quality = "fullsize"` and the key lacks `asset.download`; Immich redirects a fullsize request to `/original`, which wants that permission | add `asset.download`, or leave `quality` at `preview` |
| `thumbnail fetch failed (http 403) - fullsize needs asset.download on the key` | the same, seen by `check`: it followed the fullsize redirect to `/original` and was refused | add `asset.download`, or leave `quality` at `preview` |
| `refusing to follow the download redirect … another host` | Immich served a redirect off `server.url` (object storage, a CDN) | deliberate: the `x-api-key` header is never sent to a third host. Use `preview`, or keep originals on the Immich host |
| 404 on individual photos | Immich has no media for that asset | Skipped, and remembered for the session so it is not re-probed on every refill (`skip-missing-media`) |
| Every photo is skipped, then `hidden: no-usable-assets` | every asset in the list answered 404 | the `skip-missing-media` lines name them; a restart probes each once |
| `download interrupted for <id> (curl exit N)` or `short read` | the transfer did not finish — timeout, dropped connection, a proxy closing early | nothing is cached; the next attempt starts clean |
| `image-unreadable:<id>` | a cached file vanished under a live path (eviction, or a cache reset) | the path is dropped and re-fetched; a second failure for the same asset sets it aside for the session |
| `api-key-changed` then `library-empty`, `hidden: library-empty` | the key file now holds a key for an account with no photos | expected: the slideshow stops instead of leaving the previous account's photo on screen |
| `drop-stale-photo` | The key changed or a filter excluded the visible photo | Expected: both layers clear before the replacement appears. |
| `discard-stale-manifest` or `cache origin changed during request` | A request finished after the account or cache identity changed | Expected during a switch. If photos do not return, run `doctor` with the new key. |
| Nothing happens when idle | `display.idle_seconds` is `0`, or another idle inhibitor is active | set an idle delay, then read the console: `start-skipped:` says which reason it was |
| `start-skipped: no-manifest` | Idle timeout arrived before the list | The slideshow starts when photos arrive if you are still idle. Update older builds if a shell rescan keeps clearing the list. |
| Slideshow flashes and disappears | Input or a session lock dismissed it | Look for `hidden:` in the log and check your lock timer. |
| Bar and notifications vanish | Possible shell error | Run `omarchy restart shell` and report the error. |
| Config changes ignored | Invalid Lua or settings | Look for `oimmich config errors:` and correct the file. |
| Console says `unknown config keys: monitors` | `monitors.mode` was removed: the plugin has only ever shown the same photo on every screen, so the key never did anything | delete the `monitors` block; every screen already behaves that way |
| Photos never appear, log says `manifest unreadable` | the fetch script failed | The `oimmich manifest stderr:` line right after it says why — usually a wrong `server.api_key_file` |
| `manifest hit the 400 page cap` | the library is bigger than 400 pages of 1000, or paging is looping: the build now fails instead of caching a prefix | narrow `source.albums`, `source.people` or the date window, or raise the cap in `scripts/immich.sh` |
| Every photo appears after editing `source.albums` / `source.people` | the value is not a list — `albums = "Camera"` or `people = "<uuid>"` is rejected instead of being read as "everything" | `config errors: source.albums must be a list …` / `source.people must be a list …` |
| Console says `the source selection matched no photos` | `albums` + `people` together selected nothing, or a person UUID is wrong | run `immich.sh check`, which tests each person on its own |
| Slideshow gives up and stays away for five minutes | Five consecutive download failures | Check connectivity and permissions. Look for `fetch-failed:1 (5/5)`, then `fetch-cooldown: 5min` and `hidden: fetch-failures`. A new idle session can start after the cooldown |

Config and script problems are reported on the shell's console
(`journalctl --user -f` or the terminal that launched it).

## Development

```bash
# run the plugin in a separate shell; the overlay takes keyboard focus
OIMMICH_IDLE_MS=4000 QT_ASSUME_STDERR_HAS_CONSOLE=1 \
  quickshell -p .

# show it immediately, whatever the idle state is (handy for previewing)
OIMMICH_FORCE_SHOW=1 QT_ASSUME_STDERR_HAS_CONSOLE=1 quickshell -p .

# run the cache eviction every 5s instead of startup + six-hourly
OIMMICH_PRUNE_MS=5000 QT_ASSUME_STDERR_HAS_CONSOLE=1 quickshell -p .

# render one photo in a plain window, cycling cached previews
QML_XHR_ALLOW_FILE_READ=1 QT_ASSUME_STDERR_HAS_CONSOLE=1 \
  /usr/lib/qt6/bin/qml preview.qml

# the data layer, without the UI
config=~/.config/omarchy/oimmich/config.lua
scripts/immich.sh check "$config"
scripts/immich.sh list  "$config" | jq length
scripts/immich.sh fetch "$config" "$asset_id"  # set asset_id to a UUID first
scripts/immich.sh prune "$config"

# behaviour tests: the real plugin against a fake Immich, allow about 3 minutes
# Wayland cases take full-screen keyboard focus; use a test session
python3 -m unittest discover -s tests -v

# before publishing
omarchy plugin validate .
```

## License

MIT — see `LICENSE`.
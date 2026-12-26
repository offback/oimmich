import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Wayland
import "components"

// oimmich — an Immich photo slideshow that takes the idle
// screensaver's place.
//
// Runs inside the Omarchy shell's long-lived Quickshell process, alongside the
// bar and the lock screen, so this file must never block: every network and
// image operation is a short-lived child process (scripts/immich.sh) and the
// QML only ever reads files that already exist on disk.
//
// No qs.Commons imports on purpose: the same file has to run under
// `quickshell -p .` for development, where Omarchy's import path is absent.
Item {
  id: root

  // Injected by omarchy-shell when installed as a plugin; null in dev.
  property var shell: null

  readonly property string home: Quickshell.env("HOME") || ""
  readonly property string pluginDir: {
    // Qt.resolvedUrl(".") may or may not carry a trailing slash depending on how
    // the shell was launched; normalise it so command paths cannot run together.
    var d = String(Qt.resolvedUrl(".")).replace(/^file:\/\//, "")
    return d.charAt(d.length - 1) === "/" ? d : d + "/"
  }
  readonly property string configPath: Quickshell.env("OIMMICH_CONFIG")
    || (home + "/.config/omarchy/oimmich/config.lua")
  // Lets the dev harness shorten the idle timer without touching the user config.
  readonly property var idleOverride: Quickshell.env("OIMMICH_IDLE_MS") || ""
  // OIMMICH_FORCE_SHOW=1 shows the overlay as soon as the photo list is ready,
  // whatever the idle state is. Previewing should not require sitting still.
  // Quickshell.env returns null for an unset variable, and null !== "" is true,
  // so this has to be tested for null/undefined — the plain !== "" form left the
  // flag permanently on, which bypassed the idle timer altogether.
  readonly property bool forceShow: {
    var v = Quickshell.env("OIMMICH_FORCE_SHOW")
    return v !== null && v !== undefined && String(v) !== "" && String(v) !== "0"
  }

  property var cfg: null
  property var meta: ({})
  // Never name this `manifest`: the shell assigns the plugin's own manifest.json
  // to any plugin item that has a `manifest` property every time it rescans
  // (shell.qml _syncServices), which would overwrite the photo list with an
  // object and leave start() believing the library was never fetched.
  property var photos: []
  readonly property var manifestList: Array.isArray(photos) ? photos : []
  property var queue: []
  property var paths: ({})          // asset id -> cached file path
  property var pending: []          // asset ids waiting to be downloaded
  property int fetchGeneration: 0   // invalidates downloads started before a library reset
  property string wanted: ""        // id the UI is waiting for
  property string current: ""       // file path on screen right now
  property string currentId: ""     // asset id of the file on screen
  property var captions: ({})       // asset id -> { date, place }
  property bool shown: false
  // An idle run-up asked for the photos while the list was still being fetched.
  property bool startPending: false
  property bool sessionLocked: false
  // True once the overlay has been up long enough that input is real input: a
  // layer surface gets a synthetic hover/focus when it maps.
  property bool inputArmed: false
  property string lastEvent: "starting"
  // Consecutive failed downloads; reset by any success, see maxFetchFailures.
  property int fetchFailures: 0
  // start() refuses to run until this moment. Set when the limit is hit.
  property double fetchCooldownUntil: 0
  property bool prunedOnce: false
  // Server + key file + cache dir of the config the in-memory library came
  // from. A change here means `paths` and `captions` refer to another server.
  property string dataIdentity: ""
  // Asset ids that answered 404 this session. Immich uses 404 for "this asset
  // has no media", which does not change by waiting, so a queue refill must not
  // probe them again — and a run of them must not spawn a process each.
  property var missing: ({})
  // How often a cached file failed to decode. Once is normal (prune evicted it);
  // twice means the file itself is unreadable and re-fetching will not help.
  property var decodeFailures: ({})

  readonly property string cacheDir: cfg && cfg.cache ? cfg.cache.dir : (home + "/.cache/oimmich")
  readonly property int prefetchCount: cfg && cfg.display ? Number(cfg.display.prefetch) || 0 : 3
  readonly property int fadeMs: cfg && cfg.display ? Number(cfg.display.crossfade_ms) || 0 : 1200
  readonly property int displayMs: cfg && cfg.display ? (Number(cfg.display.seconds_per_photo) || 30) * 1000 : 30000
  readonly property var currentCaption: (currentId !== "" && captions[currentId]) ? captions[currentId] : ({})
  readonly property string captionPlace: currentCaption.place || ""
  readonly property string captionDate: currentCaption.date
    ? Qt.formatDate(new Date(currentCaption.date), "d MMM yyyy") : ""
  readonly property int idleMs: idleOverride !== ""
    ? Number(idleOverride)
    : (cfg && cfg.display ? (Number(cfg.display.idle_seconds) || 0) * 1000 : 0)

  // Five failures in a row means the server is down, not that one photo is
  // broken: Immich's 404s are handled separately as exit code 3.
  readonly property int maxFetchFailures: 5
  readonly property double fetchCooldownMs: 5 * 60 * 1000
  // How often the photo list is re-requested. immich.sh still decides whether
  // its cache is fresh (age + source signature); the timer only makes sure
  // something asks, which nothing did before.
  readonly property int manifestRefreshMs: cfg && cfg.cache
    ? Math.max(1, Number(cfg.cache.refresh_minutes) || 60) * 60000 : 0
  // Cache eviction: once at startup, then every six hours. OIMMICH_PRUNE_MS is
  // a development knob, the same way OIMMICH_IDLE_MS is.
  readonly property int pruneMs: Number(Quickshell.env("OIMMICH_PRUNE_MS")) > 0
    ? Number(Quickshell.env("OIMMICH_PRUNE_MS"))
    : 6 * 60 * 60 * 1000

  // The key file's *content* selects the account, and changing it leaves every
  // path in the config identical -- nothing else in the plugin could notice.
  readonly property string keyPath: (cfg && cfg.server) ? String(cfg.server.api_key_file) : ""

  // A request that arrives while the process it needs is already running cannot
  // be served by that run: the run started before the change. Remember it and
  // re-issue it when the run lands, instead of consuming the notification.
  property bool manifestRefreshPending: false
  property bool configReloadPending: false

  function logEvent(event) {
    lastEvent = event
    console.log("oimmich " + event)
  }

  // ---------------------------------------------------------------- lifecycle

  function start() {
    if (shown) return
    if (!cfg) {
      logEvent("start-skipped: no-valid-config")
      return
    }
    if (Date.now() < fetchCooldownUntil) {
      logEvent("start-skipped: fetch-cooldown")
      return
    }
    if (manifestList.length === 0) {
      // The first idle of a session can beat the manifest fetch. Remember the
      // request: the list landing a second later puts the photos up, instead of
      // this whole idle cycle passing with nothing on screen.
      logEvent("start-skipped: no-manifest")
      startPending = true
      refreshManifest()
      return
    }
    shown = true
    inputArmed = false
    armTimer.restart()
    logEvent("shown")
    showNext()
    lockPollTimer.start()
  }

  // Arm the run-up from the idle *state*, not only from its edge. A plugin that
  // finishes loading (config, photo list) while the session is already idle sees
  // no change signal, so the idle screen would stay blank until the next cycle.
  function armIdleRunup() {
    if (root.shown || !idle.isIdle || root.idleMs <= 0) return
    if (root.idleMs <= 1000) {
      root.start()
      return
    }
    // The idle clock started before this plugin was ready and the elapsed part is
    // not observable, so the run-up restarts whole: at worst the photos arrive one
    // delay late, and they do arrive.
    runupTimer.interval = root.idleMs - 1000
    runupTimer.restart()
  }

  function stop(reason) {
    if (!shown) return
    retryTimer.stop()
    shown = false
    inputArmed = false
    lockPollTimer.stop()
    logEvent("hidden" + (reason ? ": " + reason : ""))
  }

  // Drop everything that belongs to the previous server. Cached image paths are
  // keyed by asset id, so keeping them across a server change would keep showing
  // the old library until every id happened to be replaced — and if the new
  // server is unreachable, indefinitely. scripts/immich.sh resets its own cache
  // for the same reason; this is the in-memory half.
  function resetLibraryState(reason) {
    fetchGeneration += 1
    // A key rewrite keeps the active slideshow, but never its old frame.
    // Clearing current below blanks both layers until the new list arrives.
    retryTimer.stop()
    if (shown && reason !== "api-key-changed") stop("library-changed")
    if (current !== "") logEvent("drop-stale-photo")
    fetchFailures = 0
    fetchCooldownUntil = 0
    photos = []
    queue = []
    paths = ({})
    captions = ({})
    missing = ({})
    decodeFailures = ({})
    pending = []
    wanted = ""
    current = ""
    currentId = ""
    logEvent("library-reset:" + reason)
  }

  // ---------------------------------------------------------------- queueing

  function shuffled(list) {
    var a = list.slice(0)
    for (var i = a.length - 1; i > 0; i--) {
      var j = Math.floor(Math.random() * (i + 1))
      var t = a[i]; a[i] = a[j]; a[j] = t
    }
    return a
  }

  function refillQueue() {
    var ordered = manifestList
      .map(function (a) { return a.id })
      .filter(function (id) { return !missing[id] })
    queue = (cfg && cfg.display && cfg.display.order === "sequential") ? ordered : shuffled(ordered)
  }

  // A cached path can outlive its file: prune evicts by size, and the origin
  // reset removes everything. Qt reports the decode failure; the entry has to go,
  // or the id stays "cached" forever and every cycle paints a black frame. The
  // id is then re-fetched, which re-downloads the file — unless it has failed
  // twice, in which case the file itself is broken and the asset is set aside.
  function forgetPath(path) {
    var id = ""
    for (var key in paths) {
      if (paths[key] === path) { id = key; break }
    }
    if (id === "") return

    var next = paths
    delete next[id]
    root.paths = next

    var seen = root.decodeFailures
    seen[id] = (Number(seen[id]) || 0) + 1
    root.decodeFailures = seen

    if (seen[id] >= 2) {
      var gone = root.missing
      gone[id] = true
      root.missing = gone
      root.logEvent("image-unreadable-give-up:" + id.substring(0, 8))
    } else {
      root.logEvent("image-unreadable:" + id.substring(0, 8))
    }

    if (root.current === path) {
      root.current = ""
      root.currentId = ""
      root.retrySoon()
    } else {
      root.fillPrefetch()
    }
  }

  // A file that decodes is not broken. Clearing the strike here — not when the
  // fetch succeeds — is deliberate: a corrupt file is served from the cache, so a
  // "fetch succeeded" reset would loop (fail, re-fetch, fail, …) instead of ever
  // reaching the second strike. What proves recovery is the decode.
  function clearDecodeStrike(path) {
    if (path === "") return
    var id = ""
    for (var key in paths) {
      if (paths[key] === path) { id = key; break }
    }
    if (id === "" || decodeFailures[id] === undefined) return
    var d = root.decodeFailures
    delete d[id]
    root.decodeFailures = d
  }

  // A skipped or failed id asks for the next one through a short delay instead
  // of calling showNext() inside the process handler. Queues full of broken
  // assets then cost one process every 400ms rather than a spawn storm.
  function retrySoon() {
    if (!retryTimer.running) retryTimer.start()
  }

  // Next id worth trying, skipping anything already known to have no media.
  function nextId() {
    while (queue.length > 0) {
      var candidate = queue.shift()
      if (!missing[candidate]) return candidate
    }
    return ""
  }

  // Is this asset id part of the library that is loaded right now? Cached paths
  // are keyed by id, so an id that is absent belongs to a library that is no
  // longer loaded: another account behind the same key-file path, a changed
  // album filter, or a photo that was deleted.
  function manifestHas(id) {
    for (var i = 0; i < manifestList.length; i++) {
      var entry = manifestList[i]
      if (entry && entry.id === id) return true
    }
    return false
  }

  function showNext() {
    if (!shown) return

    var id = nextId()
    if (id === "") {
      refillQueue()
      id = nextId()
    }
    if (id === "") {
      // Nothing usable left. Saying so once and hiding beats an endless run of
      // fetches for assets that will never arrive.
      if (manifestList.length > 0) {
        logEvent("queue-empty: all-assets-missing")
        stop("no-usable-assets")
      } else {
        logEvent("queue-empty")
      }
      return
    }

    wanted = id

    if (paths[id]) {
      current = paths[id]
      currentId = id
      logEvent("show-cached")
      fillPrefetch()
      return
    }

    if (pending.indexOf(id) === -1) pending.push(id)
    logEvent("show-waiting-for-download")
    fillPrefetch()
    pump()
  }

  // Keep `prefetch` photos ahead of the visible one: the crossfade must never
  // wait on a download, and downloads must not all run at once.
  function fillPrefetch() {
    var lookahead = queue.slice(0, prefetchCount)
    if (paths[wanted] === undefined && wanted !== "") lookahead.unshift(wanted)
    for (var i = 0; i < lookahead.length; i++) {
      var id = lookahead[i]
      if (paths[id] === undefined && pending.indexOf(id) === -1) pending.push(id)
    }
    pump()
  }

  function pump() {
    if (fetchProc.running || pending.length === 0) return
    var id = pending.shift()
    fetchProc.assetId = id
    fetchProc.generation = fetchGeneration
    fetchProc.running = true
  }

  // ---------------------------------------------------------------- processes

  Process {
    id: configProc
    command: ["lua", root.pluginDir + "scripts/config-to-json.lua", root.configPath]
    stderr: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var msg = String(text).trim()
        if (msg !== "") console.log("oimmich config stderr: " + msg)
      }
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var payload
        try {
          payload = JSON.parse(text)
        } catch (e) {
          console.log("oimmich config unreadable: " + e)
          return
        }
        root.meta = payload.meta || ({})

        // Hold the last good config when the new one has errors: a typo in the
        // Lua file must not blank the screensaver mid-run.
        if (root.meta.errors && root.meta.errors.length > 0) {
          console.log("oimmich config errors: " + root.meta.errors.join("; "))
          // With a previous good config, keep running on it. With none, stay
          // dormant rather than falling back to defaults and showing nothing.
          if (root.cfg) return
          console.log("oimmich config unusable: " + root.configPath + " — fix the errors above")
          return
        }
        // A new server or key file means the previous library must not stay on
        // screen or in memory: compare identities before the config is adopted.
        var identity = [
          String(payload.config.server.url),
          String(payload.config.server.api_key_file),
          String(payload.config.cache.dir)
        ].join("\n")
        var identityChanged = root.dataIdentity !== "" && identity !== root.dataIdentity

        root.cfg = payload.config
        console.log("oimmich config loaded: idle=" + (payload.config.display.idle_seconds) + "s per=" + (payload.config.display.seconds_per_photo) + "s")

        if (identityChanged) root.resetLibraryState("server-or-key-changed")
        root.dataIdentity = identity

        if (root.meta.unknown && root.meta.unknown.length > 0) {
          console.log("oimmich unknown config keys: " + root.meta.unknown.join(", "))
        }
        root.refreshManifest()
        // Loading can finish while the session is already idle, where no
        // idle-change signal will ever arrive.
        root.armIdleRunup()
      }
    }
    onExited: function (code) {
      if (root.configReloadPending) Qt.callLater(root.reloadConfig)
    }
  }

  function refreshManifest() {
    if (!cfg) return
    // Establish the key baseline before the first list, not one poll later.
    if (configWatch.stamp === "") {
      if (!stampProc.running) stampProc.running = true
      return
    }
    if (manifestProc.running) {
      manifestRefreshPending = true
      return
    }
    manifestRefreshPending = false
    manifestProc.generation = fetchGeneration
    manifestProc.running = true
  }

  // The config can change while its Lua reader is still running, and that stamp
  // is consumed too: without the latch the edit waits for the file to change a
  // second time.
  function reloadConfig() {
    if (configProc.running) {
      configReloadPending = true
      return
    }
    configReloadPending = false
    configProc.running = true
  }

  // Eviction is a bounded walk of the cache dir and exits immediately when the
  // size cap is not reached, so it is safe to schedule.
  function runPrune() {
    if (!cfg || pruneProc.running) return
    pruneProc.running = true
  }

  Process {
    id: manifestProc
    property int generation: 0
    command: ["bash", root.pluginDir + "scripts/immich.sh", "list", root.configPath]
    stderr: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var msg = String(text).trim()
        if (msg !== "") console.log("oimmich manifest stderr: " + msg)
      }
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        if (manifestProc.generation !== root.fetchGeneration) {
          root.logEvent("discard-stale-manifest")
          return
        }
        var list
        try {
          list = JSON.parse(text)
        } catch (e) {
          console.log("oimmich manifest unreadable: " + e)
          if (!root.manifestList.length) root.stop("library-unavailable")
          return
        }
        if (!Array.isArray(list)) {
          console.log("oimmich manifest is not a list: " + JSON.stringify(String(text).substring(0, 120)))
          return
        }
        root.photos = list
        root.refillQueue()
        console.log("oimmich manifest loaded: " + list.length + " photos")
        // The cache is the only thing that grows without bound; evict once the
        // real cache dir is known, then let pruneTimer take over.
        if (!root.prunedOnce) {
          root.prunedOnce = true
          root.runPrune()
        }
        if (root.shown) {
          // The photo on screen belongs to the library that was loaded when it
          // appeared. A refresh can legitimately return a new library -- another
          // account behind the same key-file path, a changed source filter -- and
          // then the visible id is stale even though its file is still decoded in
          // a layer. Left alone it never advances: an empty list means every tick
          // finds nothing to show, so the old photo would stay up until input,
          // lock or quit.
          if (list.length === 0) {
            root.logEvent("library-empty")
            root.current = ""      // clears both layers
            root.currentId = ""
            root.stop("library-empty")
          } else if (root.currentId !== "" && !root.manifestHas(root.currentId)) {
            root.logEvent("drop-stale-photo")
            root.current = ""      // clears both layers, then the next photo loads
            root.currentId = ""
            root.showNext()
          } else if (root.current === "") {
            root.showNext()
          }
        }
        // Only a list that has something in it is worth starting on: starting on
        // an empty one asks for a refresh, and a refresh that returns another empty
        // list asks again -- a spawn loop, which is how this read before.
        if (root.forceShow && !root.shown && list.length > 0) root.start()
        // An idle run-up that ran before this list existed, and that the user has
        // not cancelled by coming back in the meantime.
        if (root.startPending && !root.shown && list.length > 0) {
          root.startPending = false
          root.start()
        }
      }
    }
    onExited: function (code) {
      // A key swap that landed while this list was in flight: that list was built
      // from the previous account, so ask again now that the slot is free.
      if (root.manifestRefreshPending) Qt.callLater(root.refreshManifest)
    }
  }

  Process {
    id: fetchProc
    property string assetId: ""
    property int generation: 0
    command: ["bash", root.pluginDir + "scripts/immich.sh", "fetch", root.configPath, assetId]
    stderr: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var msg = String(text).trim()
        if (msg !== "") console.log("oimmich fetch stderr: " + msg)
      }
    }
    stdout: StdioCollector { id: fetchOut; waitForEnd: true }
    property string fetchedPath: ""

    onExited: function (code) {
      if (fetchProc.generation !== root.fetchGeneration) {
        root.pump()
        return
      }
      var lines = String(fetchOut.text || "").split(/\r?\n/).map(function (l) { return l.trim() })
      var path = lines.length > 0 ? lines[0] : ""

      // The script answers with the image path and then its caption. Refuse
      // anything that is not an absolute image path, so a mis-parsed answer can
      // never reach an Image source (which renders as a black screen).
      if (!/^\/.*\.(jpe?g|png|webp|avif|heic|heif)$/i.test(path)) {
        console.log("oimmich bad-fetch-output: " + JSON.stringify(String(fetchOut.text || "").substring(0, 120)))
        path = ""
      }
      if (code === 0 && path !== "") {
        root.fetchFailures = 0
        if (lines.length > 1 && lines[1] !== "") {
          try {
            var meta = JSON.parse(lines[1])
            var caps = root.captions
            caps[fetchProc.assetId] = meta
            root.captions = caps
          } catch (e) {
            // A caption is decoration: never let it break showing the photo.
          }
        }
        // Qt writes through a JS object: reassign so bindings notice.
        var next = root.paths
        next[fetchProc.assetId] = path
        root.paths = next

        if (root.shown && root.wanted === fetchProc.assetId) {
          root.current = path
          root.currentId = fetchProc.assetId
          root.logEvent("show-downloaded")
          root.fillPrefetch()
        }
      } else if (code === 3) {
        // Asset has no media (an AppleDouble stub or a broken import). Remember
        // it for the session: otherwise every queue refill probes it again, and
        // a run of them spawns a bash+curl process per id back to back. The
        // rewrite is what makes the change visible to refillQueue's filter.
        root.logEvent("skip-missing-media")
        var gone = root.missing
        gone[fetchProc.assetId] = true
        root.missing = gone
        if (root.shown && root.wanted === fetchProc.assetId) root.retrySoon()
      } else {
        root.fetchFailures += 1
        root.logEvent("fetch-failed:" + code + " (" + root.fetchFailures + "/" + root.maxFetchFailures + ")")
        if (root.fetchFailures >= root.maxFetchFailures) {
          // The server is not answering. Without this, showNext() walks the
          // whole queue, refills it and starts again: one child process and one
          // curl timeout per photo, forever. Drop the pending downloads, hide,
          // and refuse to start again for a few minutes.
          root.pending = []
          root.fetchCooldownUntil = Date.now() + root.fetchCooldownMs
          root.logEvent("fetch-cooldown: " + Math.round(root.fetchCooldownMs / 60000) + "min")
          root.stop("fetch-failures")
          return
        }
        if (root.shown && root.wanted === fetchProc.assetId) root.retrySoon()
      }
      root.pump()
    }
  }

  Process {
    id: lockProc
    // No -q: quiet mode swallows stdout and every poll then reads "unlocked".
    command: ["bash", "-c", "omarchy-shell lock isLocked 2>/dev/null || echo false"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var locked = String(text || "").trim() === "true"
        root.sessionLocked = locked
        if (locked) root.stop("session-locked")
      }
    }
  }

  Process {
    id: pruneProc
    command: ["bash", root.pluginDir + "scripts/immich.sh", "prune", root.configPath]
    // The script reports what it did on stderr ("cache ok: ..." or
    // "pruned N file(s); ..."), so that prefix lands in the shell console next
    // to everything else the plugin says.
    stderr: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var msg = String(text).trim()
        if (msg !== "") console.log("oimmich prune: " + msg)
      }
    }
  }

  // ---------------------------------------------------------------- triggers

  Timer {
    id: configWatch
    interval: 1500
    repeat: true
    running: true
    // FileView is the documented way to watch, but the Lua config is read by a
    // child process anyway; polling its nanosecond mtime is one stat every 1.5s.
    property string stamp: ""
    property string keyStamp: ""
    onTriggered: {
      stampProc.running = true
    }
  }

  Process {
    id: stampProc
    // Two files matter: the config (settings and sources) and the key file, whose
    // content picks the account. Editing a key in place leaves the config byte
    // for byte identical, so without this the slideshow would keep showing the
    // previous account until the hourly refresh came round.
    command: ["bash", "-c",
      "for f in \"$1\" \"$2\"; do stat -Lc '%y:%z:%i:%s' -- \"$f\" 2>/dev/null || echo missing; done",
      "_", root.configPath, root.keyPath]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var parts = String(text || "").split(/\r?\n/)
        var configStamp = parts.length > 0 ? parts[0].trim() : ""
        var keyStamp = parts.length > 1 ? parts[1].trim() : ""
        if (configWatch.stamp === "") {
          configWatch.stamp = configStamp
          configWatch.keyStamp = keyStamp
          root.refreshManifest()
          return
        }
        if (configStamp !== configWatch.stamp) {
          configWatch.stamp = configStamp
          root.reloadConfig()
        }
        if (keyStamp !== configWatch.keyStamp) {
          configWatch.keyStamp = keyStamp
          root.logEvent("api-key-changed")
          root.resetLibraryState("api-key-changed")
          root.refreshManifest()
        }
      }
    }
  }

  IdleMonitor {
    id: idle
    // Constant, never rebuilt: the run-up to the configured delay is timed
    // locally. Rebuilding this on config load left the monitor silent.
    timeout: 1
    respectInhibitors: true
    enabled: true
    onIsIdleChanged: {
      // Before the overlay is up, any activity cancels the run-up. Once it is
      // up, the compositor reports "active" simply because our own overlay
      // mapped, so dismissal is left to real key/pointer input.
      if (!isIdle) {
        runupTimer.stop()
        // Any activity cancels a start that was waiting on the manifest.
        root.startPending = false
      } else {
        root.armIdleRunup()
      }
    }
  }

  Timer {
    id: runupTimer
    repeat: false
    onTriggered: root.start()
  }

  Timer {
    id: armTimer
    // Long enough to outlast the hover/focus a layer surface receives when it
    // maps, and the second one it gets when the photo finishes loading.
    interval: 2000
    repeat: false
    onTriggered: root.inputArmed = true
  }

  Timer {
    id: advanceTimer
    interval: Math.max(1000, root.displayMs)
    repeat: true
    running: root.shown && root.current !== ""
    onTriggered: root.showNext()
  }

  Timer {
    id: retryTimer
    // Enough delay that a queue of dead ids cannot fork bash+curl back to back,
    // short enough that one bad photo costs nothing visible.
    interval: 400
    repeat: false
    onTriggered: root.showNext()
  }

  Timer {
    id: lockPollTimer
    interval: 2000
    repeat: true
    running: false
    onTriggered: if (!lockProc.running) lockProc.running = true
  }

  Timer {
    id: manifestRefreshTimer
    // One full refresh_minutes between requests. immich.sh still applies its
    // own age check, so a tick that lands a second early just re-reads the
    // cache and the next one rebuilds.
    interval: root.manifestRefreshMs > 0 ? root.manifestRefreshMs : 3600000
    repeat: true
    running: root.manifestRefreshMs > 0
    onTriggered: root.refreshManifest()
  }

  Timer {
    id: pruneTimer
    interval: root.pruneMs
    repeat: true
    running: root.cfg !== null
    onTriggered: root.runPrune()
  }

  Component.onCompleted: {
    configProc.running = true
    configWatch.running = true
  }

  // ---------------------------------------------------------------- surfaces

  // One layer-shell overlay per monitor, above normal windows. The session lock
  // draws above this, but it is cancelled outright when the session locks so no
  // timer keeps running behind the lock screen.
  Variants {
    model: Quickshell.screens

    PanelWindow {
      required property var modelData
      screen: modelData

      visible: root.shown
      color: "black"
      anchors { top: true; bottom: true; left: true; right: true }
      WlrLayershell.namespace: "oimmich"
      WlrLayershell.layer: WlrLayer.Overlay
      WlrLayershell.keyboardFocus: WlrKeyboardFocus.Exclusive
      exclusionMode: ExclusionMode.Ignore

      Crossfade {
        anchors.fill: parent
        imagePath: root.current
        fadeMs: root.fadeMs
        displayMs: root.displayMs
        fill: root.cfg && root.cfg.sizing ? root.cfg.sizing.fill : "blur"
        blurStrength: root.cfg && root.cfg.sizing ? Number(root.cfg.sizing.blur_strength) : 1.0
        darken: root.cfg && root.cfg.sizing ? Number(root.cfg.sizing.darken) : 0.08
        kenBurns: root.cfg && root.cfg.display ? !!root.cfg.display.ken_burns : true
        onFailed: function (path) { root.forgetPath(path) }
        onLoaded: function (path) { root.clearDecodeStrike(path) }
      }

      Overlay {
        anchors.fill: parent
        showClock: root.cfg && root.cfg.overlay ? !!root.cfg.overlay.clock : false
        showDate: root.cfg && root.cfg.overlay ? !!root.cfg.overlay.date : false
        showCaption: root.cfg && root.cfg.overlay ? !!root.cfg.overlay.caption : false
        position: root.cfg && root.cfg.overlay && root.cfg.overlay.position
          ? String(root.cfg.overlay.position) : "bottom-left"
        captionPlace: root.captionPlace
        captionDate: root.captionDate
      }

      // Any key or pointer movement dismisses, the way the terminal screensaver
      // treats input: otherwise a stray overlay would leave the desktop hidden.
      Item {
        anchors.fill: parent
        focus: true
        Keys.onPressed: function (event) {
          if (!root.inputArmed) { event.accepted = true; return }
          root.stop("key")
          event.accepted = true
        }
      }

      MouseArea {
        anchors.fill: parent
        hoverEnabled: true
        // Mapping the surface, and again when the photo replaces the blank first
        // frame, both deliver a pointer position that the user never moved.
        // Dismiss only on sustained travel: several motion events, 40px total.
        property real lastX: -1
        property real lastY: -1
        property real travel: 0
        property int motions: 0

        onClicked: if (root.inputArmed) root.stop("click")
        onWheel: if (root.inputArmed) root.stop("wheel")
        onPositionChanged: function (mouse) {
          if (!root.inputArmed) return
          if (lastX < 0) { lastX = mouse.x; lastY = mouse.y; return }
          travel += Math.abs(mouse.x - lastX) + Math.abs(mouse.y - lastY)
          lastX = mouse.x
          lastY = mouse.y
          motions += 1
          if (travel > 40 && motions >= 3) root.stop("pointer")
        }
      }
    }
  }
}

import QtQuick
import QtQuick.Effects

// One photo, full-bleed, with no black bars: the same image is drawn twice —
// cropped and blurred underneath, fitted on top. A portrait on a landscape
// screen therefore gets blurred side panels instead of empty space, and a wide
// photo on a tall screen gets blurred top and bottom bands.
//
// Pure QtQuick on purpose: no Omarchy/Quickshell imports, so this file can be
// rendered in a plain Qt window while developing and reused verbatim inside the
// shell plugin.
Item {
  id: root

  property string source: ""
  // "blur" (default) | "black" | "solid"
  property string fill: "blur"
  property color solidColor: "#0d0d0d"
  property real blurStrength: 0.8
  property real darken: 0.12

  // Ken Burns: extra scale reached over kenBurnsMs while running.
  property real kenBurns: 0.05
  property int kenBurnsMs: 30000
  property bool running: true

  // Emitted once when the file cannot be decoded — which is what a pruned cache
  // entry looks like from here: a path that is still valid, a file that is gone.
  // The caller drops the entry so the id is re-fetched instead of painted black.
  signal failed(string path)
  // Emitted when the photo decodes. The caller uses it to forget an earlier
  // decode failure for the same asset: a file that reloads fine was not broken.
  signal loaded(string path)
  property bool reported: false
  onSourceChanged: reported = false

  readonly property bool ready: fg.status === Image.Ready
  readonly property bool blurred: fill === "blur"

  clip: true

  Rectangle {
    anchors.fill: parent
    visible: !root.blurred
    color: root.fill === "black" ? "black" : root.solidColor
  }

  // Under-layer: cropped to cover. Decoded at reduced size on purpose — it is
  // about to be blurred, so full resolution there is wasted memory and time.
  Image {
    id: bg
    anchors.fill: parent
    visible: root.blurred
    source: root.source
    fillMode: Image.PreserveAspectCrop
    asynchronous: false
    cache: false
    smooth: true
    sourceSize.width: Math.max(1, Math.min(Math.round(root.width * 0.5), 2048))
    sourceSize.height: Math.max(1, Math.min(Math.round(root.height * 0.5), 2048))
  }

  MultiEffect {
    anchors.fill: bg
    source: bg
    visible: root.blurred && bg.status === Image.Ready
    blurEnabled: true
    blur: root.blurStrength
    blurMax: 96
    blurMultiplier: 1.25
    brightness: -root.darken
    contrast: -root.darken * 0.5
  }

  // Over-layer: the whole photo, nothing cropped.
  Image {
    id: fg
    anchors.fill: parent
    source: root.source
    fillMode: Image.PreserveAspectFit
    asynchronous: false
    cache: false
    smooth: true
    sourceSize.width: Math.round(root.width)
    sourceSize.height: Math.round(root.height)
    transformOrigin: Item.Center
    scale: 1.0 + root.kenBurns * root.kenBurnsEase

    onStatusChanged: {
      if (status === Image.Ready) {
        root.loaded(root.source)
      } else if (status === Image.Error && !root.reported) {
        root.reported = true
        root.failed(root.source)
      }
    }
  }

  // Ken Burns, stepped rather than animated per frame. The zoom is kenBurns over
  // kenBurnsMs — 5% across 30 s, so at most 0.2% a second. A handful of steps a
  // second looks the same as animating every frame, and every frame of this
  // surface is a full-screen composite with the blurred band underneath redrawn.
  // Animating it on the frame clock held an idle screen at 50-85% of a Vega iGPU;
  // stepping it costs about 1%.
  property int kenBurnsFps: 8
  property real kenBurnsProgress: 0
  readonly property bool zooming: kenBurns > 0 && running && fg.status === Image.Ready
  // Easing.InOutSine, the curve the zoom had when it was a NumberAnimation.
  readonly property real kenBurnsEase: 0.5 - 0.5 * Math.cos(Math.PI * kenBurnsProgress)

  Timer {
    id: kenBurnsTimer
    interval: Math.max(40, Math.round(1000 / Math.max(1, root.kenBurnsFps)))
    repeat: true
    running: root.zooming
    property double startedAt: 0
    onRunningChanged: if (running) startedAt = Date.now()
    onTriggered: {
      const span = Math.max(2000, root.kenBurnsMs)
      const elapsed = (Date.now() - startedAt) / span
      root.kenBurnsProgress = elapsed >= 1 ? 1 : elapsed
      if (elapsed >= 1) stop()
    }
  }
}

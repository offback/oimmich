"""Regression checks for Service.qml process lifecycle and file stamps."""
import os
import pathlib
import re
import subprocess
import tempfile
import unittest

SERVICE = pathlib.Path(__file__).resolve().parent.parent / "Service.qml"


class ServiceRegressions(unittest.TestCase):
    def test_reset_invalidates_inflight_fetch_before_any_result_handling(self):
        source = SERVICE.read_text()
        reset = source.split("function resetLibraryState(reason) {", 1)[1].split("\n  }", 1)[0]
        pump = source.split("function pump() {", 1)[1].split("\n  }", 1)[0]
        fetch = source.split("id: fetchProc", 1)[1].split("id: lockProc", 1)[0]
        handler = fetch.split("onExited: function (code) {", 1)[1]
        self.assertIn("fetchGeneration += 1", reset)
        self.assertIn("fetchProc.generation = fetchGeneration", pump)
        guard = re.search(r"if\s*\(fetchProc\.generation\s*!==\s*root\.fetchGeneration\)\s*\{([^}]*)\}", handler)
        self.assertIsNotNone(guard, "stale fetch result must be discarded")
        self.assertIn("root.pump()", guard.group(1))
        self.assertLess(guard.start(), handler.index("root.fetchFailures = 0"))

    def test_file_stamp_detects_same_second_same_size_rewrite(self):
        source = SERVICE.read_text()
        command = re.search(r'"for f in .*?; done"', source)
        self.assertIsNotNone(command)
        self.assertIn("%y", command.group())
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "config"
            path.write_text("AAAA")
            os.utime(path, ns=(1_700_000_000_100_000_000, 1_700_000_000_100_000_000))
            first = subprocess.check_output(["stat", "-Lc", "%y:%s", str(path)])
            path.write_text("BBBB")
            os.utime(path, ns=(1_700_000_000_200_000_000, 1_700_000_000_200_000_000))
            second = subprocess.check_output(["stat", "-Lc", "%y:%s", str(path)])
            self.assertNotEqual(first, second)


    def test_photo_list_is_not_named_manifest(self):
        # The shell assigns the plugin's own manifest.json object to every plugin
        # item that declares a `manifest` property, on each registry rescan
        # (shell.qml _syncServices -> `kept.manifest = shell.publicPluginManifest(m)`).
        # A photo list stored under that name is replaced by an object, so
        # manifestList reads empty and the screensaver never comes up.
        source = SERVICE.read_text()
        self.assertNotIn("property var manifest:", source)
        self.assertNotIn("property var manifest ", source)
        self.assertNotIn("root.manifest =", source)
        self.assertIn("property var photos: []", source)
        self.assertIn("Array.isArray(photos) ? photos : []", source)

    def test_start_that_beat_the_manifest_retries_when_it_lands(self):
        source = SERVICE.read_text()
        start = source.split("function start() {", 1)[1].split("\n  }", 1)[0]
        skip = re.search(r"if\s*\(manifestList\.length === 0\)\s*\{([^}]*)\}", start)
        self.assertIsNotNone(skip, "start() must handle an empty photo list")
        self.assertIn("startPending = true", skip.group(1))
        self.assertIn("refreshManifest()", skip.group(1))

        handler = source.split("id: manifestProc", 1)[1]
        retry = re.search(r"if\s*\(root\.startPending && !root\.shown && list\.length > 0\)\s*\{([^}]*)\}", handler)
        self.assertIsNotNone(retry, "a pending start must be honoured when the list lands")
        self.assertIn("root.start()", retry.group(1))

        idle = source.split("onIsIdleChanged: {", 1)[1].split("\n  }", 1)[0]
        self.assertIn("root.startPending = false", idle)
        # The idle state, not just its edges, must arm the run-up: a plugin that
        # loads while the session is already idle never sees a change signal.
        self.assertIn("root.armIdleRunup()", idle)

    def test_already_idle_session_is_armed_after_loading(self):
        source = SERVICE.read_text()
        arm = source.split("function armIdleRunup() {", 1)[1].split("\n  }", 1)[0]
        self.assertIn("idle.isIdle", arm)
        self.assertIn("runupTimer.restart()", arm)

        config = source.split("id: configProc", 1)[1].split("id: manifestProc", 1)[0]
        self.assertIn("root.armIdleRunup()", config,
                      "a config that loads while idle must arm the run-up")


if __name__ == "__main__":
    unittest.main()

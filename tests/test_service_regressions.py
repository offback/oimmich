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


if __name__ == "__main__":
    unittest.main()

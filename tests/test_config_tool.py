#!/usr/bin/env python3
"""scripts/oimmich-config: the settings tool's non-interactive paths.

The menu is a thin layer over these -- `get`, `set`, `timing`, `albums`,
`people` -- so the interesting behaviour is testable without a terminal: what a
value becomes in the file, what happens to a bad one, and what the tool does (and
does not) do to the API key and to shell.json.

No quickshell and no overlay: a temporary HOME, a temporary config, a temporary
shell.json, and the fake Immich where a server is needed.
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fake_immich

REPO = pathlib.Path(__file__).resolve().parent.parent
TOOL = REPO / "scripts" / "oimmich-config"
LOADER = REPO / "scripts" / "config-to-json.lua"

HAYLIE = "dddddddd-0000-4000-8000-00000000000a"
CAMERA_1 = "eeeeeeee-0000-4000-8000-000000000001"
CAMERA_2 = "eeeeeeee-0000-4000-8000-000000000002"


class ConfigTool(unittest.TestCase):
    def setUp(self):
        for tool in ("lua", "jq", "curl"):
            if shutil.which(tool) is None:
                self.skipTest("%s is not on PATH" % tool)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="oimmich-tool-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / ".config" / "omarchy" / "oimmich").mkdir(parents=True)
        self.config = self.home / ".config" / "omarchy" / "oimmich" / "config.lua"
        self.keyfile = self.home / ".config" / "omarchy" / "oimmich" / "api-key"
        self.keyfile.write_text("KEY-A\n")
        self.keyfile.chmod(0o600)
        self.shell_json = self.home / ".config" / "omarchy" / "shell.json"
        self.env = dict(os.environ, HOME=str(self.home),
                        OIMMICH_CONFIG=str(self.config),
                        OIMMICH_SHELL_JSON=str(self.shell_json))

    # -- helpers ---------------------------------------------------------

    def run_tool(self, *args, env=None):
        return subprocess.run([str(TOOL), *args], env=env or self.env,
                              capture_output=True, text=True, timeout=60)

    def effective(self):
        """The plugin's own view of the config: merged and validated."""
        proc = subprocess.run(["lua", str(LOADER), str(self.config)],
                              capture_output=True, text=True, timeout=60)
        return json.loads(proc.stdout)

    def serve(self, port):
        self.config.write_text(
            'return {\n'
            '  server = { url = "http://127.0.0.1:%d", api_key_file = "%s" },\n'
            '  cache = { dir = "%s" },\n'
            '}\n' % (port, self.keyfile, self.tmp / "cache"))

    # -- get / set -------------------------------------------------------

    def test_get_on_a_fresh_install_answers_the_defaults(self):
        proc = self.run_tool("get", "display.idle_seconds")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "150")
        self.assertFalse(self.config.exists(), "get must not create the config")

    def test_set_writes_a_config_the_plugin_accepts(self):
        proc = self.run_tool("set", "display.idle_seconds=300",
                             "display.seconds_per_photo=20")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        merged = self.effective()
        self.assertEqual(merged["meta"]["errors"], [])
        self.assertEqual(merged["config"]["display"]["idle_seconds"], 300)
        self.assertEqual(merged["config"]["display"]["seconds_per_photo"], 20)

    def test_set_then_get_round_trips_a_list(self):
        proc = self.run_tool("set", "source.albums=%s,%s" % (CAMERA_1, CAMERA_2))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.run_tool("get", "source.albums")
        self.assertEqual(json.loads(proc.stdout), [CAMERA_1, CAMERA_2])

    def test_a_rejected_value_leaves_the_file_alone(self):
        self.assertEqual(self.run_tool("set", "display.idle_seconds=300").returncode, 0)
        before = self.config.read_bytes()
        proc = self.run_tool("set", "display.idle_seconds=abc")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("0-86400", proc.stderr)
        self.assertEqual(self.config.read_bytes(), before)

    def test_an_unknown_setting_is_refused(self):
        proc = self.run_tool("set", "display.idle_second=300")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unknown setting", proc.stderr)
        self.assertFalse(self.config.exists())

    def test_a_hand_written_config_is_backed_up_before_it_is_replaced(self):
        # Written by hand: no marker line, so the tool treats it as someone
        # else's file. It still may rewrite it (that is what the tool is for),
        # but never without a copy of what was there.
        self.config.write_text('return { display = { idle_seconds = 42 } }\n')
        original = self.config.read_bytes()
        proc = self.run_tool("set", "display.seconds_per_photo=20")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        backups = list(self.config.parent.glob("config.lua.*.bak"))
        self.assertEqual(len(backups), 1, backups)
        self.assertEqual(backups[0].read_bytes(), original)

    # -- the API key is not the tool's business ---------------------------

    def test_the_key_file_is_never_read_or_changed(self):
        before = self.keyfile.read_bytes()
        stamp = self.keyfile.stat().st_mtime_ns
        proc = self.run_tool("set", "display.idle_seconds=120")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.keyfile.read_bytes(), before)
        self.assertEqual(self.keyfile.stat().st_mtime_ns, stamp)
        # And it is not echoed anywhere, not even in the doctor's output.
        doctor = self.run_tool("doctor")
        self.assertNotIn("KEY-A", doctor.stdout + doctor.stderr)

    # -- timing: config + the shell's idle keys ---------------------------

    def test_timing_writes_the_inactivity_timeout_and_the_lock(self):
        self.shell_json.write_text(json.dumps(
            {"bar": {"position": "top"}, "idle": {"screensaver": 150, "lock": 600}}))
        proc = self.run_tool("timing", "--idle", "60", "--lock-after", "10")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        self.assertEqual(self.effective()["config"]["display"]["idle_seconds"], 60)
        shell = json.loads(self.shell_json.read_text())
        # Absolute seconds since idle: 60 to start the photos, ten minutes on.
        self.assertEqual(shell["idle"]["lock"], 660)
        self.assertEqual(shell["idle"]["screensaver"], 0)
        self.assertEqual(shell["bar"], {"position": "top"}, "other keys must survive")
        self.assertEqual(len(list(self.shell_json.parent.glob("shell.json.*.bak"))), 1)

    # -- catalogs --------------------------------------------------------

    def test_albums_and_people_come_from_the_server(self):
        server, port = fake_immich.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.serve(port)

        proc = self.run_tool("albums", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        albums = json.loads(proc.stdout)
        self.assertEqual([a["name"] for a in albums], ["Camera", "Camera", "Trip 2024"])
        self.assertEqual({a["id"] for a in albums}, {CAMERA_1, CAMERA_2,
                                                     "eeeeeeee-0000-4000-8000-000000000003"})

        proc = self.run_tool("people", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        people = json.loads(proc.stdout)
        self.assertIn({"id": HAYLIE, "name": "Haylie", "hidden": False}, people)

    def test_control_characters_in_names_are_stripped_for_the_terminal(self):
        # Album and person names come from the server and are printed. An escape
        # sequence there repaints the terminal (or writes the clipboard via OSC
        # 52), so the human output is stripped while the JSON keeps the bytes.
        server, port = fake_immich.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.serve(port)

        human = self.run_tool("people")
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertNotIn("\x1b", human.stdout)
        self.assertIn("Mallory", human.stdout)

        raw = self.run_tool("people", "--json")
        names = [p["name"] for p in json.loads(raw.stdout)]
        self.assertTrue(any(n and "\x1b" in n for n in names),
                        "the catalog itself should keep the name as stored: %r" % names)

    def test_link_puts_the_tool_on_a_path_directory(self):
        bindir = self.tmp / "bin"
        proc = self.run_tool("link", "--dir", str(bindir))
        self.assertEqual(proc.returncode, 0, proc.stderr)

        target = bindir / "oimmich-config"
        self.assertTrue(target.is_symlink(), "no symlink at %s" % target)
        self.assertEqual(target.resolve(), TOOL.resolve())
        # Running it again must not complain or change what it points at.
        again = self.run_tool("link", "--dir", str(bindir))
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(target.resolve(), TOOL.resolve())

    def test_link_refuses_to_clobber_a_real_file_without_force(self):
        bindir = self.tmp / "bin"
        bindir.mkdir()
        (bindir / "oimmich-config").write_text("#!/bin/sh\n")

        proc = self.run_tool("link", "--dir", str(bindir))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not a symlink", proc.stderr)
        self.assertEqual((bindir / "oimmich-config").read_text(), "#!/bin/sh\n")

        forced = self.run_tool("link", "--dir", str(bindir), "--force")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertTrue((bindir / "oimmich-config").is_symlink())

    # -- the update check -------------------------------------------------

    def seed_latest(self, tag, age_seconds=0):
        """What the tool would have cached after a successful GitHub check."""
        cache = self.tmp / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / ".immich-latest").write_text(
            "%d %s\n" % (int(time.time()) - age_seconds, tag))

    def test_doctor_says_when_the_server_is_behind(self):
        server, port = fake_immich.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.serve(port)          # the fake answers version 3.4.0
        self.seed_latest("v9.9.9")

        proc = self.run_tool("doctor")
        self.assertIn("v9.9.9 is available", proc.stdout)
        self.assertIn("runs 3.4.0", proc.stdout)

    def test_doctor_says_up_to_date_when_it_is(self):
        server, port = fake_immich.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.serve(port)
        self.seed_latest("v1.0.0")

        proc = self.run_tool("doctor")
        self.assertIn("up to date", proc.stdout)
        self.assertNotIn("is available", proc.stdout)

    def test_no_update_check_when_it_is_switched_off(self):
        # No cache and OIMMICH_NO_NET=1: the line is absent, and nothing was asked
        # of GitHub to find that out.
        server, port = fake_immich.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.serve(port)

        proc = self.run_tool("doctor", env=dict(self.env, OIMMICH_NO_NET="1"))
        self.assertIn("server   version", proc.stdout)
        self.assertNotIn("is available", proc.stdout)
        self.assertNotIn("up to date", proc.stdout)

    def test_a_catalog_failure_is_reported_not_guessed(self):
        # A server that is not there: the tool must not write an empty list of
        # albums and pretend the library has none.
        self.serve(9)  # discard port: nothing listens
        proc = self.run_tool("albums", "--json")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")

    # -- the menu ---------------------------------------------------------

    def test_the_photos_menu_shows_names_next_to_the_ids(self):
        # A UUID on its own tells nobody which person it is, and the menu is where
        # the choice is reviewed.
        server, port = fake_immich.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.serve(port)
        self.assertEqual(self.run_tool("set", "source.albums=%s" % CAMERA_2,
                                       "source.people=%s" % HAYLIE).returncode, 0)

        env = dict(self.env, OIMMICH_NO_FZF="1")
        proc = subprocess.run([str(TOOL)], env=env, capture_output=True,
                              text=True, input="1\nb\n", timeout=60)
        out = proc.stdout
        self.assertIn("Haylie", out)
        self.assertIn(HAYLIE, out)
        self.assertIn("Camera", out)
        self.assertIn(CAMERA_2, out)

    def test_the_numbered_picker_lists_name_and_id_and_accepts_a_number(self):
        server, port = fake_immich.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.serve(port)

        env = dict(self.env, OIMMICH_NO_FZF="1")
        # photos -> choose albums -> take the first one -> back out
        proc = subprocess.run([str(TOOL)], env=env, capture_output=True,
                              text=True, input="1\n1\n1\nb\n", timeout=60)
        self.assertIn("Camera", proc.stdout)
        self.assertIn(CAMERA_1, proc.stdout)
        self.assertEqual(json.loads(self.run_tool("get", "source.albums").stdout), [CAMERA_1])

    def test_an_id_that_is_no_longer_on_the_server_is_flagged(self):
        # Renamed, deleted, or another account: say so instead of showing a bare
        # UUID as if it were fine.
        server, port = fake_immich.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.serve(port)
        self.assertEqual(self.run_tool(
            "set", "source.people=dddddddd-0000-4000-8000-0000000000ff").returncode, 0)

        env = dict(self.env, OIMMICH_NO_FZF="1")
        proc = subprocess.run([str(TOOL)], env=env, capture_output=True,
                              text=True, input="1\nb\n", timeout=60)
        self.assertIn("not in this account any more", proc.stdout)


if __name__ == "__main__":
    unittest.main()

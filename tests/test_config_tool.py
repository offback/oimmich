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

    # -- what the api key travels over ------------------------------------

    def doctor_for(self, url, verify=None):
        """Doctor for one server.url, offline: no GitHub, no real host.

        A plugin install and a shell.json are created so the plugin/screensaver
        checks pass: the point of these tests is one particular warning, and a
        pre-existing failure (ok=1) would hide whether the warning caused one.
        """
        (self.home / ".config/omarchy/plugins/io.github.offback.oimmich").mkdir(
            parents=True, exist_ok=True)
        self.shell_json.write_text(json.dumps({"idle": {"screensaver": 0, "lock": 660}}))
        self.config.write_text(
            'return {\n'
            '  server = { url = "%s", api_key_file = "%s"%s },\n'
            '  cache = { dir = "%s" },\n'
            '}\n' % (url, self.keyfile,
                     '' if verify is None else ', verify_tls = %s' % verify,
                     self.tmp / "cache"))
        return self.run_tool("doctor", env=dict(self.env, OIMMICH_NO_NET="1"))

    def test_doctor_warns_when_the_key_goes_out_over_plain_http(self):
        # .invalid never resolves (RFC 6761), so the check fails fast. The warning
        # must not depend on the server answering: an unreachable host over http is
        # still an unencrypted key.
        proc = self.doctor_for("http://oimmich-test.invalid:2283")
        self.assertIn("WARN http, not https", proc.stdout)
        self.assertIn("cleartext to oimmich-test.invalid", proc.stdout)
        self.assertIn("(http, cleartext)", proc.stdout)
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("something above needs attention", proc.stdout)

    def test_doctor_does_not_warn_about_plain_http_on_loopback(self):
        server, port = fake_immich.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        proc = self.doctor_for("http://127.0.0.1:%d" % port)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("server   http://127.0.0.1:%d  (http)" % port, proc.stdout)
        self.assertNotIn("WARN", proc.stdout)
        self.assertNotIn("cleartext", proc.stdout)
        self.assertIn("all checks passed", proc.stdout)

    def test_doctor_warns_when_tls_verification_is_off(self):
        proc = self.doctor_for("https://oimmich-test.invalid", verify="false")
        self.assertIn("verify_tls = false", proc.stdout)
        self.assertIn("WARN verify_tls = false", proc.stdout)
        self.assertIn("whoever answers", proc.stdout)
        self.assertNotEqual(proc.returncode, 0, proc.stdout)

    def test_doctor_stays_quiet_when_tls_verification_is_on(self):
        proc = self.doctor_for("https://oimmich-test.invalid")
        self.assertIn("tls      verify_tls = true", proc.stdout)
        self.assertIn("(https)", proc.stdout)
        self.assertNotIn("WARN", proc.stdout)

    def test_a_cleartext_url_is_also_noted_where_the_config_is_loaded(self):
        # stderr, and not only in doctor: `get`/`set` are what people run, and doctor
        # is what they run after something already looks wrong. stdout stays clean so
        # `get` is still machine-readable.
        self.config.write_text(
            'return {\n'
            '  server = { url = "http://oimmich-test.invalid:2283", api_key_file = "%s" },\n'
            '  cache = { dir = "%s" },\n'
            '}\n' % (self.keyfile, self.tmp / "cache"))

        proc = self.run_tool("get", "display.idle_seconds")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "150")
        self.assertIn("the api key is sent unencrypted to oimmich-test.invalid",
                      proc.stderr)

        # And the loopback case says nothing, so a local test server is not noisy.
        self.config.write_text(
            'return {\n'
            '  server = { url = "http://127.0.0.1:2283", api_key_file = "%s" },\n'
            '  cache = { dir = "%s" },\n'
            '}\n' % (self.keyfile, self.tmp / "cache"))
        quiet = self.run_tool("get", "display.idle_seconds")
        self.assertEqual(quiet.returncode, 0, quiet.stderr)
        self.assertNotIn("unencrypted", quiet.stderr)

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
                              text=True, input="2\nb\n", timeout=60)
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
                              text=True, input="2\n1\n1\nb\n", timeout=60)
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
                              text=True, input="2\nb\n", timeout=60)
        self.assertIn("not in this account any more", proc.stdout)


    # -- the server section of the menu -----------------------------------

    def test_set_server_url_fills_in_https_for_a_bare_host(self):
        # What people type: the host, not a scheme. A bare name is https.
        self.assertEqual(self.run_tool("set", "server.url=im.gearcc.com").returncode, 0)
        self.assertEqual(self.run_tool("get", "server.url").stdout.strip(),
                         "https://im.gearcc.com")

    def test_set_server_url_puts_a_lan_host_and_port_on_http(self):
        # A self-hosted server on the LAN has no certificate: https there is a dead
        # end, so a host:port is taken as http.
        self.assertEqual(self.run_tool("set", "server.url=192.168.10.21:2283").returncode, 0)
        self.assertEqual(self.run_tool("get", "server.url").stdout.strip(),
                         "http://192.168.10.21:2283")

    def test_a_url_with_a_scheme_is_left_alone(self):
        self.assertEqual(self.run_tool(
            "set", "server.url=https://im.gearcc.com/immich/").returncode, 0)
        self.assertEqual(self.run_tool("get", "server.url").stdout.strip(),
                         "https://im.gearcc.com/immich")

    def test_the_server_menu_shows_the_key_file_without_showing_the_key(self):
        self.assertEqual(self.run_tool("set", "server.url=https://im.gearcc.com").returncode, 0)
        proc = subprocess.run([str(TOOL)], env=dict(self.env, OIMMICH_NO_FZF="1"),
                              capture_output=True, text=True, input="1\nb\nq\n", timeout=60)
        self.assertIn("mode 600", proc.stdout)
        self.assertIn("6 bytes", proc.stdout)
        self.assertNotIn("KEY-A", proc.stdout)
        self.assertNotIn("KEY-A", proc.stderr)

    def test_a_fresh_install_opens_the_server_section_first(self):
        # Nothing on the old menu could set the url, and it is the one setting
        # without which nothing else means anything: ask for it first.
        self.assertFalse(self.config.exists())
        proc = subprocess.run([str(TOOL)], env=dict(self.env, OIMMICH_NO_FZF="1"),
                              capture_output=True, text=True,
                              input="1\nim.gearcc.com\nb\ns\n", timeout=60)
        self.assertIn("your Immich server's address", proc.stdout)
        self.assertIn("url set to https://im.gearcc.com", proc.stdout)
        self.assertEqual(json.loads(self.read_effective())["config"]["server"]["url"],
                         "https://im.gearcc.com")

    def test_server_url_choice_does_not_prompt_for_other_settings_or_connect(self):
        self.assertEqual(self.run_tool("set", "server.url=https://old.example.com").returncode, 0)
        proc = subprocess.run([str(TOOL)], env=dict(self.env, OIMMICH_NO_FZF="1"),
                              capture_output=True, text=True,
                              input="1\n1\nnew.example.com\nb\nq\ny\n", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("url set to https://new.example.com", proc.stdout)
        self.assertNotIn("path to the api key file", proc.stdout)
        self.assertNotIn("asking https://new.example.com", proc.stdout)
        self.assertEqual(self.run_tool("get", "server.url").stdout.strip(),
                         "https://new.example.com")

    def test_the_server_menu_tests_the_connection_before_anything_is_saved(self):
        server, port = fake_immich.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.serve(port)
        before = self.config.read_text()

        proc = subprocess.run([str(TOOL)], env=dict(self.env, OIMMICH_NO_FZF="1",
                                                    OIMMICH_NO_NET="1"),
                              capture_output=True, text=True, input="1\n4\nb\nq\n", timeout=60)
        self.assertIn("the connection works", proc.stdout)
        self.assertEqual(self.config.read_text(), before, "q must not write the config")

    def read_effective(self):
        proc = subprocess.run(["lua", str(LOADER), str(self.config)],
                              capture_output=True, text=True, timeout=60)
        return proc.stdout


if __name__ == "__main__":
    unittest.main()

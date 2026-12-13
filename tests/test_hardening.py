#!/usr/bin/env python3
"""The three properties the security pass added to the data layer.

1. The API key never appears on a command line. ``/proc/<pid>/cmdline`` is
   readable, so a curl started with ``-H "x-api-key: ..."`` hands the key to every
   process on the machine for the life of the request; the script now passes a
   0600 curl config instead.
2. What the cache writes is private to the user: directories 0700, files 0600,
   whatever the caller's umask was.
3. ``oimmich-config cache --clear`` is ``rm -rf``, so it refuses anything that is
   not a private subdirectory of $HOME or /tmp -- "$HOME/.." included.

The first two run the real script against the fake server; the third uses a
canary directory it must not delete.
"""
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fake_immich

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "immich.sh"
TOOL = REPO / "scripts" / "oimmich-config"
ASSET = "aaaaaaaa-0000-4000-8000-000000000001"

# Distinctive, and not one of the fake's libraries: the point is the string, not
# the account it opens.
SECRET = "SECRET-ARGV-PROBE-0123456789"


class Hardening(unittest.TestCase):
    def setUp(self):
        for tool in ("lua", "jq", "curl"):
            if shutil.which(tool) is None:
                self.skipTest("%s is not on PATH" % tool)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="oimmich-hard-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / ".config/omarchy/oimmich").mkdir(parents=True)
        self.key = self.home / ".config/omarchy/oimmich/api-key"
        self.key.write_text("KEY-A\n")
        self.key.chmod(0o600)
        self.cache = self.home / ".cache/oimmich"
        self.config = self.home / ".config/omarchy/oimmich/config.lua"
        self.env = dict(os.environ, HOME=str(self.home),
                        OIMMICH_CONFIG=str(self.config),
                        OIMMICH_SHELL_JSON=str(self.home / "shell.json"))

    def serve(self, port, key_text="KEY-A"):
        self.key.write_text(key_text + "\n")
        self.config.write_text(
            'return {\n'
            '  server = { url = "http://127.0.0.1:%d", api_key_file = "%s" },\n'
            '  cache = { dir = "%s" },\n'
            '}\n' % (port, self.key, self.cache))

    def test_insecure_key_permissions_fail_before_network_access(self):
        self.serve(9)
        for mode in (0o644, 0o640, 0o666):
            with self.subTest(mode=oct(mode)):
                self.key.chmod(mode)
                proc = subprocess.run(["bash", str(SCRIPT), "list", str(self.config)],
                                      env=self.env, capture_output=True, text=True, timeout=15)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("API key file permissions", proc.stderr)
                self.assertIn("chmod 600", proc.stderr)
                self.assertEqual(stat.S_IMODE(self.key.stat().st_mode), mode)

    # -- 1: no key in any command line ------------------------------------

    def test_the_api_key_never_appears_in_a_process_command_line(self):
        if not pathlib.Path("/proc/self/cmdline").exists():
            self.skipTest("no /proc on this system")
        # A slow list keeps curl alive long enough to look at it.
        server, port = fake_immich.start(slow=4.0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.serve(port, key_text=SECRET)

        proc = subprocess.Popen(["bash", str(SCRIPT), "list", str(self.config)],
                                env=self.env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        try:
            time.sleep(1.2)
            exposed = []
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                try:
                    raw = pathlib.Path("/proc/%s/cmdline" % pid).read_bytes().decode("utf-8", "replace")
                except OSError:
                    continue
                if SECRET in raw:
                    exposed.append(pid)
            self.assertEqual(exposed, [],
                             "the api key is visible in the argv of pid(s) %s" % exposed)
        finally:
            proc.wait(timeout=30)

        leftovers = [p.name for p in self.cache.glob(".headers.*")] if self.cache.exists() else []
        self.assertEqual(leftovers, [], "the curl header file outlived the run")

    # -- 2: the cache is private ------------------------------------------

    def test_the_cache_is_readable_only_by_its_owner(self):
        server, port = fake_immich.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.serve(port)

        # A permissive umask in the caller must not leak through.
        env = dict(self.env)
        subprocess.run(["bash", "-c", "umask 022; exec bash %s fetch %s %s"
                        % (SCRIPT, self.config, ASSET)],
                       env=env, capture_output=True, timeout=60)

        dirs = [self.cache, self.cache / "img"]
        for d in dirs:
            self.assertTrue(d.is_dir(), d)
            self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700, d)
        files = [p for p in self.cache.rglob("*") if p.is_file()]
        self.assertTrue(files, "fetch wrote nothing")
        for f in files:
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f)

    # -- 3: the delete guard ----------------------------------------------

    def run_clear(self, cache_dir):
        self.config.write_text(
            'return {\n'
            '  server = { url = "http://127.0.0.1:9", api_key_file = "%s" },\n'
            '  cache = { dir = "%s" },\n'
            '}\n' % (self.key, cache_dir))
        return subprocess.run([str(TOOL), "cache", "--clear"], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def test_clearing_the_cache_refuses_a_path_above_home(self):
        # The parent of home, named without ".." on purpose: `rm -rf dir/..` has
        # its own refusal, so a test built on that would pass without the guard
        # doing anything. This path is one the old string comparison allowed and
        # rm would have deleted.
        canary = self.tmp / "canary.txt"
        canary.write_text("do not delete me\n")

        proc = self.run_clear(str(self.tmp))
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("refusing", proc.stderr)
        self.assertTrue(canary.exists(), "the tool deleted outside the cache")
        self.assertTrue(self.home.is_dir(), "the tool deleted the home directory")

    def test_clearing_the_cache_still_works_for_the_real_one(self):
        self.cache.mkdir(parents=True)
        (self.cache / "img").mkdir()
        (self.cache / "img" / "x.jpg").write_text("photo")

        proc = self.run_clear(str(self.cache))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.cache.is_dir(), "the cache directory should be re-created")
        self.assertFalse((self.cache / "img" / "x.jpg").exists(), "the cache was not cleared")


if __name__ == "__main__":
    unittest.main()

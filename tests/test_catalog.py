#!/usr/bin/env python3
"""The album and person catalogs the config tool builds its pickers from.

``immich.sh albums`` and ``immich.sh people`` exist so the tool can offer real
albums and real faces without ever reading the API key itself: the tool shells
out and this script authenticates, exactly as the plugin does.

These run the script directly against the fake server -- no quickshell, no
overlay, under a second per case -- because the interesting failure is the list
itself: an album or person that a picker cannot show is one a user cannot choose.
"""
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fake_immich

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "immich.sh"

CONFIG = """return {{
  server = {{ url = "http://127.0.0.1:{port}", api_key_file = "{key}" }},
  cache = {{ dir = "{cache}" }},
}}
"""

HAYLIE = "dddddddd-0000-4000-8000-00000000000a"
UNNAMED = "dddddddd-0000-4000-8000-00000000000d"


class Catalog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for tool in ("lua", "jq", "curl"):
            if shutil.which(tool) is None:
                raise unittest.SkipTest("%s is not on PATH" % tool)
        cls.server, cls.port = fake_immich.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def run_cmd(self, command, key="KEY-A"):
        """Run one catalog command. Returns (returncode, parsed JSON or None, stderr)."""
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="oimmich-catalog-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "key").write_text(key + "\n")
        (tmp / "key").chmod(0o600)
        (tmp / "cache").mkdir()
        config = tmp / "config.lua"
        config.write_text(CONFIG.format(port=self.port, key=tmp / "key",
                                        cache=tmp / "cache"))
        proc = subprocess.run(["bash", str(SCRIPT), command, str(config)],
                              capture_output=True, text=True, timeout=60)
        data = json.loads(proc.stdout) if proc.returncode == 0 else None
        return proc.returncode, data, proc.stderr

    def test_albums_carry_ids_names_and_counts(self):
        rc, albums, err = self.run_cmd("albums")
        self.assertEqual(rc, 0, err)
        assert albums is not None
        self.assertEqual([a["name"] for a in albums], ["Camera", "Camera", "Trip 2024"])
        self.assertEqual([a["count"] for a in albums], [2, 5, 1])
        # Two albums share a name; a picker that keyed on the name would show
        # one of them twice and make the other unreachable.
        self.assertEqual(len({a["id"] for a in albums}), 3, albums)

    def test_albums_without_album_read_fail_loudly(self):
        rc, albums, err = self.run_cmd("albums", key="KEY-B")
        self.assertNotEqual(rc, 0)
        self.assertIn("album.read", err)
        self.assertIsNone(albums)

    def test_people_carry_ids_and_the_names_immich_has(self):
        rc, people, err = self.run_cmd("people")
        self.assertEqual(rc, 0, err)
        assert people is not None
        by_name = {p["name"]: p["id"] for p in people if p["name"]}
        self.assertEqual(by_name["Haylie"], HAYLIE)
        # Immich labels arrive as typed, trailing space included. The tool
        # shows them; matching is the script's job (trimmed, case-insensitive).
        self.assertIn("Connie ", [p["name"] for p in people])

    def test_an_unnamed_cluster_is_listed_with_a_null_name(self):
        rc, people, err = self.run_cmd("people")
        self.assertEqual(rc, 0, err)
        assert people is not None
        unnamed = [p for p in people if p["name"] is None]
        self.assertEqual(len(unnamed), 1, people)
        self.assertEqual(unnamed[0]["id"], UNNAMED)
        self.assertFalse(unnamed[0]["hidden"])

    def test_people_without_person_read_fail_loudly(self):
        rc, people, err = self.run_cmd("people", key="KEY-C")
        self.assertNotEqual(rc, 0)
        self.assertIn("person.read", err)
        self.assertIsNone(people)


if __name__ == "__main__":
    unittest.main()

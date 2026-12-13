#!/usr/bin/env python3
"""source.people: the slideshow, but only the photos of the people you name.

These run ``scripts/immich.sh list`` directly against the fake Immich -- no
quickshell, no overlay, under a second each -- because the interesting failure
is the *selection*: a filter that silently matches nobody, or worse, everything.

What is asserted is the manifest: the ids the plugin will actually show.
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

HAYLIE = "dddddddd-0000-4000-8000-00000000000a"
SAM = "dddddddd-0000-4000-8000-00000000000b"
A1 = "aaaaaaaa-0000-4000-8000-000000000001"
A2 = "aaaaaaaa-0000-4000-8000-000000000002"
C1 = "cccccccc-0000-4000-8000-000000000001"

# JSON string literals are valid Lua string literals, so the same helper covers
# the malformed case (people = "<one uuid>") as well as the list.
CONFIG = """return {{
  server = {{ url = "http://127.0.0.1:{port}", api_key_file = "{key}" }},
  source = {{ mode = "newest"{extra} }},
  display = {{ order = "sequential", seconds_per_photo = 3, crossfade_ms = 200,
               idle_seconds = 0 }},
  cache = {{ dir = "{cache}" }},
}}
"""

NOT_SET = object()


def lua(value):
    if isinstance(value, str):
        return json.dumps(value)
    return "{" + ", ".join(json.dumps(v) for v in value) + "}"


class PeopleFilter(unittest.TestCase):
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

    def run_list(self, key="KEY-A", people=NOT_SET):
        """One manifest build. Returns (returncode, ids, stderr)."""
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="oimmich-people-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        key_file = tmp / "key"
        key_file.write_text(key + "\n")
        key_file.chmod(0o600)
        (tmp / "cache").mkdir()

        extra = "" if people is NOT_SET else ", people = " + lua(people)
        config = tmp / "config.lua"
        config.write_text(CONFIG.format(port=self.port, key=key_file,
                                        cache=tmp / "cache", extra=extra))

        proc = subprocess.run(["bash", str(SCRIPT), "list", str(config)],
                              capture_output=True, text=True, timeout=60)
        ids = []
        if proc.returncode == 0:
            ids = [asset["id"] for asset in json.loads(proc.stdout)]
        return proc.returncode, ids, proc.stderr

    def test_no_people_key_keeps_every_photo(self):
        # The default has to stay "the library": this is the regression that
        # would show an empty screensaver to everyone without the option.
        rc, ids, err = self.run_list()
        self.assertEqual(rc, 0, err)
        self.assertEqual(ids, [A2, A1], err)   # mode = newest

    def test_person_uuid_selects_only_that_persons_photos(self):
        rc, ids, err = self.run_list(people=[HAYLIE])
        self.assertEqual(rc, 0, err)
        self.assertEqual(ids, [A1], err)
        self.assertNotIn(A2, ids, err)

    def test_two_people_are_a_union(self):
        rc, ids, err = self.run_list(people=[HAYLIE, SAM])
        self.assertEqual(rc, 0, err)
        self.assertEqual(sorted(ids), sorted([A1, A2]), err)

    def test_a_uuid_needs_no_extra_permission(self):
        # KEY-C has photos but not person.read: a UUID must not require it.
        rc, ids, err = self.run_list(key="KEY-C", people=[HAYLIE])
        self.assertEqual(rc, 0, err)
        self.assertEqual(ids, [C1], err)

    def test_names_resolve_when_the_key_can_read_people(self):
        rc, ids, err = self.run_list(people=["Haylie"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(ids, [A1], err)

    def test_names_without_person_read_fail_loudly(self):
        # The bad outcome is not an error, it is a blank screensaver: the name
        # has to be refused, with the reason.
        rc, ids, err = self.run_list(key="KEY-C", people=["Haylie"])
        self.assertNotEqual(rc, 0, "a name lookup without person.read must fail")
        self.assertIn("person.read", err)
        self.assertEqual(ids, [])

    def test_an_unknown_name_is_an_error_not_an_empty_library(self):
        rc, ids, err = self.run_list(people=["Nobody"])
        self.assertNotEqual(rc, 0)
        self.assertIn("person not found: Nobody", err)

    def test_a_bare_string_is_rejected(self):
        # albums = nil-ish values have this guard because silently reading them
        # as "no selection" shows the whole library on an idle screen.
        rc, ids, err = self.run_list(people=HAYLIE)
        self.assertNotEqual(rc, 0)
        self.assertIn("source.people must be a list", err)

    def test_names_ignore_case_and_padding(self):
        # Immich labels arrive as typed: "Connie " with a trailing space, and a
        # user writes "connie". An exact comparison would match nobody.
        rc, ids, err = self.run_list(people=["connie"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(ids, [A1], err)
        rc, ids, err = self.run_list(people=[" HAYLIE "])
        self.assertEqual(rc, 0, err)
        self.assertEqual(ids, [A1], err)

    def test_a_selection_that_matches_nothing_says_so(self):
        rc, ids, err = self.run_list(people=["00000000-0000-4000-8000-000000000000"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(ids, [])
        self.assertIn("matched no photos", err)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""A stand-in for Immich: one library per API key, in memory, no dependencies.

The plugin authenticates with an ``x-api-key`` header, so a different key is a
different account here exactly as it is on a real server. That is what makes an
account switch testable without two Immich instances: swap the key file, and the
next list request answers with the other library.

Libraries are keyed by key string; the assets are ``(id, fileCreatedAt)`` pairs.
An unknown key gets an empty library, which is the interesting case for the
privacy tests: a valid answer, no photos.

Only the endpoints ``scripts/immich.sh`` actually calls are implemented:
``POST /api/search/metadata`` (list) and ``GET /api/assets/<id>/thumbnail``
(fetch), plus ``/api/server/version`` and ``/api/albums`` so ``check`` works.

``slow`` delays every list response, which is how the "refresh is already in
flight when the key changes" race is reproduced.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import pathlib
import threading
import time

ASSET_DIR = pathlib.Path(__file__).resolve().parent / "assets"
THUMBNAIL = (ASSET_DIR / "thumb.jpg").read_bytes()

# Two photos for the "signed in" account, none for the empty one, one for the
# third. Ids keep a per-library prefix so a failed assertion says which library
# a path came from.
LIBS = {
    "KEY-A": [
        ("aaaaaaaa-0000-4000-8000-000000000001", "2024-01-01T10:00:00.000Z"),
        ("aaaaaaaa-0000-4000-8000-000000000002", "2024-01-02T10:00:00.000Z"),
    ],
    "KEY-B": [],
    "KEY-C": [
        ("cccccccc-0000-4000-8000-000000000001", "2024-02-01T10:00:00.000Z"),
    ],
}

# Which people appear in which asset, and what the server calls them. Keyed by
# asset id so the libraries above stay readable; an asset with no entry has no
# recognised faces, exactly like a screenshot.
ASSET_PEOPLE = {
    "aaaaaaaa-0000-4000-8000-000000000001": ["dddddddd-0000-4000-8000-00000000000a",
                                             "dddddddd-0000-4000-8000-00000000000c"],
    "aaaaaaaa-0000-4000-8000-000000000002": ["dddddddd-0000-4000-8000-00000000000b"],
    "cccccccc-0000-4000-8000-000000000001": ["dddddddd-0000-4000-8000-00000000000a"],
}
PERSON_NAMES = {
    "dddddddd-0000-4000-8000-00000000000a": "Haylie",
    "dddddddd-0000-4000-8000-00000000000b": "Sam",
    # Immich keeps whatever was typed, trailing space and all.
    "dddddddd-0000-4000-8000-00000000000c": "Connie ",
    # An unnamed face cluster: no label, still selectable by UUID.
    "dddddddd-0000-4000-8000-00000000000d": None,
    # A name carrying a terminal escape. Catalogs print names, so anything that
    # renders them has to strip control characters first.
    "dddddddd-0000-4000-8000-00000000000e": "\x1b[31mMallory",
}
# Keys whose person.read is granted. The others get Immich's 403 body, which is
# what a name lookup has to report instead of quietly matching nobody.
KEYS_WITH_PERSON_READ = {"KEY-A"}

# Albums, with two sharing a name on purpose: Immich allows it, and a picker
# keyed on the name would show one of them twice and hide the other.
ALBUMS = [
    {"id": "eeeeeeee-0000-4000-8000-000000000001", "albumName": "Camera", "assetCount": 2},
    {"id": "eeeeeeee-0000-4000-8000-000000000002", "albumName": "Camera", "assetCount": 5},
    {"id": "eeeeeeee-0000-4000-8000-000000000003", "albumName": "Trip 2024", "assetCount": 1},
]
# KEY-B is the account that cannot read albums: `check` has to say so rather
# than report "0 albums".
KEYS_WITH_ALBUM_READ = {"KEY-A", "KEY-C"}


def asset_payload(assets, count=None):
    items = [{
        "id": asset_id,
        "width": 1600,
        "height": 900,
        "originalMimeType": "image/jpeg",
        "type": "IMAGE",
        "fileCreatedAt": created,
        "originalFileName": "test-%s.jpg" % asset_id[:4],
    } for asset_id, created in assets]
    return {"assets": {"count": len(items) if count is None else count, "items": items}}


class FakeImmich(ThreadingHTTPServer):
    """Threaded, with the per-run list delay kept on the server object."""

    daemon_threads = True
    slow: float = 0.0
    # What `?size=fullsize` answers with: None = serve the image, otherwise a
    # Location to redirect to. Real Immich 302s to `original?` (or to a signed
    # object-storage URL when originals live in S3), so the fetch has to resolve
    # both shapes.
    fullsize_redirect: str | None = None
    # A key without asset.download: /original answers 403. Lets a test prove that
    # following the fullsize redirect actually tests the permission it needs.
    deny_original: bool = False
    # Every path this server was asked for, so a test can prove a request was
    # never made -- e.g. that the api key was not sent to a foreign host.
    requests_seen: list[str]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.requests_seen = []
        self.fullsize_redirect = None
        self.deny_original = False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def srv(self) -> FakeImmich:
        """self.server, with the per-run state this fake hangs on it."""
        return self.server  # type: ignore[return-value]

    # the harness prints its own assertions; access logs are noise
    def log_message(self, format, *args):  # noqa: A002 - signature is Qt's
        pass

    def _json(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            request = json.loads(body or b"{}")
        except ValueError:
            request = {}

        if not self.path.startswith("/api/search/metadata"):
            self._json({}, 404)
            return

        # Page 1 is the whole library. Later pages, and any cursor walk, are
        # empty -- which is how immich.sh knows the walk is complete.
        finished = int(request.get("page") or 1) > 1 or bool(request.get("cursor"))
        # Only the first page is slow: the point is a list that is still running
        # when the key file changes, not a slow walk.
        if self.srv.slow and not finished:
            time.sleep(self.srv.slow)
        assets = [] if finished else LIBS.get(self.headers.get("x-api-key", ""), [])
        # filter.personIds.any, the one filter these tests configure. Other keys
        # are ignored rather than emulated: album behaviour is tested against a
        # real server, and a fake that guesses would prove nothing.
        wanted = (((request.get("filter") or {}).get("personIds") or {}).get("any")) or []
        if wanted:
            assets = [a for a in assets
                      if set(ASSET_PEOPLE.get(a[0], ())) & set(wanted)]
        self._json(asset_payload(assets))

    def do_GET(self):
        self.srv.requests_seen.append(self.path)
        if self.path.startswith("/api/server/version"):
            self._json({"major": 3, "minor": 4, "patch": 0})
            return
        if self.path.startswith("/api/people"):
            if self.headers.get("x-api-key", "") not in KEYS_WITH_PERSON_READ:
                self._json({"message": "Missing required permission: person.read"}, 403)
                return
            people = [{"id": pid, "name": name} for pid, name in PERSON_NAMES.items()]
            self._json({"people": people, "total": len(people), "hidden": 0})
            return
        if self.path.startswith("/api/albums"):
            if self.headers.get("x-api-key", "") not in KEYS_WITH_ALBUM_READ:
                self._json({"message": "Missing required permission: album.read"}, 403)
                return
            self._json(ALBUMS)
            return
        if self.path.startswith("/api/assets/") and "/thumbnail" in self.path:
            if self.srv.fullsize_redirect and "size=fullsize" in self.path:
                self.send_response(302)
                self.send_header("location", self.srv.fullsize_redirect)
                self.send_header("content-length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("content-type", "image/jpeg")
            self.send_header("content-length", str(len(THUMBNAIL)))
            self.end_headers()
            self.wfile.write(THUMBNAIL)
            return
        if self.path.startswith("/api/assets/") and "/original" in self.path:
            if self.srv.deny_original or "x-api-key" not in {k.lower() for k in self.headers.keys()}:
                self._json({"message": "Missing required permission: asset.download"}, 403)
                return
            self.send_response(200)
            self.send_header("content-type", "image/jpeg")
            self.send_header("content-length", str(len(THUMBNAIL)))
            self.end_headers()
            self.wfile.write(THUMBNAIL)
            return
        self._json({}, 404)


def start(slow=0.0):
    """Start the server on an ephemeral port. Returns (server, port)."""
    server = FakeImmich(("127.0.0.1", 0), Handler)
    server.slow = slow
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


if __name__ == "__main__":
    import sys
    srv, port = start(slow=float(sys.argv[1]) if len(sys.argv) > 1 else 0.0)
    print("fake immich on 127.0.0.1:%d (keys: %s)" % (port, ", ".join(LIBS)))
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        srv.shutdown()

#!/usr/bin/env bash
# immich.sh — the only part of the plugin that talks to Immich.
#
# QML cannot set request headers on Image.source and Quickshell has no HTTP
# client, so all network and cache work happens here and the overlay only ever
# reads local files. Runs inside the shell process, so nothing may block: each
# call does one bounded thing and exits.
#
#   immich.sh check  <config.json>            verify server, key and permissions
#   immich.sh list   <config.json> [--force]  asset manifest (JSON array on stdout)
#   immich.sh fetch  <config.json> <asset-id> one preview into the cache, prints its path
#   immich.sh prune  <config.json>            evict oldest files over the size cap
#   immich.sh albums <config.json>            album catalog for the config tool
#   immich.sh people <config.json>            person catalog for the config tool
#
# Config comes from scripts/config-to-json.lua, already merged and validated.

set -euo pipefail

# Everything this script writes is someone's photo library: private, and not the
# business of another account on the same machine. 077 makes new dirs 700 and new
# files 600 without touching the user's own umask.
umask 077

CMD=${1:-}
CFG=${2:-}
ARG=${3:-}

die() { printf '%s\n' "$*" >&2; exit 1; }
note() { printf '%s\n' "$*" >&2; }

[[ -n $CMD && -n $CFG ]] || die "usage: immich.sh <check|list|fetch|prune> <config.json|config.lua> [arg]"
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

# Accept the user's config.lua directly. QML cannot write files, and piping the
# merged config through stdin would need a close the caller cannot perform, so
# the merged copy is written here, where the cache dir is already known.
#
# Every value below is then read from SNAP, one immutable copy of that JSON.
# Helpers overlap by design (a fetch, a manifest refresh and a prune can run at
# once) and each of them rewrites cache/config.json, so two separate reads of
# that file could pair the old server URL with the new API key file — and send
# the new key to the old server. One snapshot makes that impossible.
SNAP=""
if [[ $CFG == *.lua ]]; then
  # On exit 2 the loader still prints the merged defaults *with* its error list,
  # so report those rather than a bare "loader failed": the message is the only
  # thing a user sees on the shell console.
  if ! merged=$(lua "$SCRIPT_DIR/config-to-json.lua" "$CFG"); then
    errs=$(jq -r '(.meta.errors // []) | join("; ")' <<<"$merged" 2>/dev/null) || errs=""
    die "config errors: ${errs:-config loader failed: $CFG}"
  fi
  errors=$(jq -r '(.meta.errors // []) | join("; ")' <<<"$merged")
  [[ -z $errors ]] || die "config errors: $errors"
  cache=$(jq -r '.config.cache.dir // empty' <<<"$merged")
  [[ -n $cache ]] || die "config has no cache.dir"
  mkdir -p "$cache"
  SNAP=$(jq -c '{config: .config}' <<<"$merged")
  # Still written, for tooling and for `jq .` by hand; never read back.
  printf '%s\n' "$SNAP" > "$cache/config.json.tmp.$$" &&
    mv -f "$cache/config.json.tmp.$$" "$cache/config.json"
else
  [[ -r $CFG ]] || die "cannot read config: $CFG"
  SNAP=$(cat -- "$CFG")
fi
[[ -n $SNAP ]] || die "empty config: $CFG"

jqr() { jq -r "$1" <<<"$SNAP"; }

URL=$(jqr '.config.server.url')
KEY_FILE=$(jqr '.config.server.api_key_file')
VERIFY_TLS=$(jqr '.config.server.verify_tls')
QUALITY=$(jqr '.config.sizing.quality')
CACHE_DIR=$(jqr '.config.cache.dir')
MAX_GB=$(jqr '.config.cache.max_gb')
REFRESH_MIN=$(jqr '.config.cache.refresh_minutes')
STILLS_ONLY=$(jqr '.config.source.stills_only')
MODE=$(jqr '.config.source.mode')
FROM=$(jqr '.config.source.from // empty')
TO=$(jqr '.config.source.to // empty')
ALBUMS=$(jq -c '.config.source.albums // []' <<<"$SNAP")
# A malformed albums value would be read as "no selection"; refuse it rather
# than quietly walking the whole library.
jq -e 'type == "array"' <<<"$ALBUMS" >/dev/null || die "config source.albums must be a list"
PEOPLE=$(jq -c '.config.source.people // []' <<<"$SNAP")
# Same reasoning: a bare string here would otherwise be read as "everyone".
jq -e 'type == "array"' <<<"$PEOPLE" >/dev/null || die "config source.people must be a list"

# Lock the directory, not the origin file (which is atomically replaced).
# Read the key under that lock so a queued worker cannot restore an old key.
mkdir -p "$CACHE_DIR"
exec {cache_fd}<"$CACHE_DIR"
flock -x "$cache_fd"
unlock_cache() { flock -u "$cache_fd"; }
relock_cache() {
  flock -x "$cache_fd"
  if [[ $(cat "$ORIGIN_FILE" 2>/dev/null) != "$ORIGIN" ]]; then
    if [[ -n ${1:-} ]]; then rm -f -- "$1"; fi
    die "cache origin changed during request; discarded stale result"
  fi
}

[[ -f $KEY_FILE && -r $KEY_FILE ]] || die "API key file not readable: $KEY_FILE (see README: create it 0600)"
KEY_MODE=$(stat -Lc %a -- "$KEY_FILE") || die "cannot inspect API key file permissions: $KEY_FILE"
[[ $KEY_MODE == 600 ]] || die "API key file permissions are $KEY_MODE, expected 600: chmod 600 -- '$KEY_FILE'"
KEY=$(tr -d '[:space:]' < "$KEY_FILE")
[[ -n $KEY ]] || die "API key file is empty: $KEY_FILE"

MANIFEST="$CACHE_DIR/manifest.json"
MANIFEST_STAMP="$CACHE_DIR/manifest.json.at"
# Signature of the source selection. A cached manifest is only valid for the
# albums/date window/filters it was built from: without this, editing
# source.albums in config.lua changed nothing until the cache aged out, which
# reads as "my config is ignored".
MANIFEST_SRC="$CACHE_DIR/manifest.json.src"
# Which server and key filled this cache. A cache is not portable between
# servers, and it is not portable between accounts on the same server.
ORIGIN_FILE="$CACHE_DIR/origin"
IMG_DIR="$CACHE_DIR/img"
mkdir -p "$IMG_DIR"
# Existing caches from before the umask were 0755 with world-readable captions;
# tighten the directories on every run rather than only for new installs.
chmod 700 -- "$CACHE_DIR" "$IMG_DIR" 2>/dev/null || true

# Bind the cache to its origin before anything is fetched. Without this, changing
# server.url or the key left a still-fresh manifest and its images in place: the
# previous library kept being shown under the new configuration, restarts
# included, because an unreachable new server just means "keep the old manifest".
# The key itself is never stored — only the first 16 hex digits of its sha256.
#
# The image quality belongs here too: a cached file is keyed by asset id alone,
# so a preview cached yesterday would answer a fullsize request today and the
# setting would look dead until eviction happened to replace it.
ORIGIN=$(printf '%s\n%s\n%s\n' "$URL" "$(printf '%s' "$KEY" | sha256sum | cut -c1-16)" "$QUALITY" |
         sha256sum | cut -d' ' -f1)
if [[ ! -f $ORIGIN_FILE || $(cat "$ORIGIN_FILE" 2>/dev/null) != "$ORIGIN" ]]; then
  had_cache=0
  if [[ -s $MANIFEST ]]; then had_cache=1; fi
  # In-flight downloads use a leading-dot temp name; leave those alone.
  if [[ -n $(find "$IMG_DIR" -maxdepth 1 -type f ! -name '.*' -print -quit) ]]; then
    had_cache=1
  fi
  find "$IMG_DIR" -maxdepth 1 -type f ! -name '.*' -delete || die "cannot reset image cache"
  rm -f "$MANIFEST" "$MANIFEST_STAMP" "$MANIFEST_SRC"
  printf '%s\n' "$ORIGIN" > "$ORIGIN_FILE.tmp.$$" && mv -f "$ORIGIN_FILE.tmp.$$" "$ORIGIN_FILE"
  if (( had_cache )); then note "cache reset: server, api key or image quality changed"; fi
fi

# Only cache readers need to retain the lock through their initial lookup.
case $CMD in list|fetch) ;; *) unlock_cache ;; esac

# The api key must not travel on a command line: /proc/<pid>/cmdline is readable,
# so a curl started with -H "x-api-key: ..." hands the key to every process on the
# machine for the life of the request. One 0600 curl config per run carries the
# header instead; every call in that run, including redirect re-requests,
# inherits it. The leading dot keeps prune and the origin reset off the file, and
# the trap removes it.
HDR_FILE=""
cleanup_headers() { [[ -n $HDR_FILE ]] && rm -f -- "$HDR_FILE"; return 0; }
trap cleanup_headers EXIT

HDR_FILE=$(mktemp "$CACHE_DIR/.headers.XXXXXX") || die "cannot create a header file in $CACHE_DIR"
chmod 600 -- "$HDR_FILE"
# curl reads `header = "..."` from a config file; the value is escaped for it.
printf 'header = "x-api-key: %s"\n' "$(printf '%s' "$KEY" | sed 's/[\\"]/\\&/g')" > "$HDR_FILE" ||
  die "cannot write $HDR_FILE"

# Older curl can reject a large Content-Length but cannot enforce
# --max-filesize on a chunked response while streaming. Refuse to run rather
# than silently accepting an unbounded body on those clients.
CURL_VERSION=$(curl --version | awk 'NR == 1 { print $2 }') || die "curl is required"
if [[ ! $CURL_VERSION =~ ^([0-9]+)\.([0-9]+)\. ]]; then
  die "cannot determine curl version: $CURL_VERSION"
fi
if (( 10#${BASH_REMATCH[1]} < 8 || (10#${BASH_REMATCH[1]} == 8 && 10#${BASH_REMATCH[2]} < 4) )); then
  die "curl 8.4 or newer is required to bound chunked response bodies"
fi

# `--proto '=https,http'` is not about server.url (already checked by the loader):
# it stops any other scheme -- file://, ftp://, dict:// -- from being fetched or
# redirected to, which matters because the header file above is handed to every
# request this array makes. http is still allowed on purpose: loopback test
# servers and the README's "http if you must" case.
CURL_BASE=(curl -sS --connect-timeout 5 --max-time 45 --retry 2 --retry-delay 1
           --proto '=https,http'
           -K "$HDR_FILE" -H 'accept: application/json')
[[ $VERIFY_TLS == "false" ]] && CURL_BASE+=(-k)
# Bound bytes *during* transfer, before an API body enters Bash command
# substitution or a download can fill the cache. curl >= 8.4 enforces this
# even without Content-Length (including chunked responses); HTTP headers
# alone are not a trustworthy limit. Keep fullsize photos useful while refusing
# unreasonably large single assets.
API_MAX_BYTES=$((8 * 1024 * 1024))
ASSET_MAX_BYTES=$((64 * 1024 * 1024))
# --fail-with-body for API JSON so an HTML error page is never parsed as data;
# the image fetch needs the status code instead, so it uses the bare array.
CURL=("${CURL_BASE[@]}" --max-filesize "$API_MAX_BYTES" --fail-with-body)

# Never let an API response or a config value become shell syntax: ids and
# paths are passed as argv and validated before they touch the filesystem.
is_uuid() { [[ $1 =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]]; }

api_get() { "${CURL[@]}" "$URL$1"; }

api_post() { "${CURL[@]}" -H 'content-type: application/json' -d "$2" "$URL$1"; }

# One image download, following Immich's redirects by hand.
#
# `?size=fullsize` is answered with a redirect -- `location: original?` here,
# and a signed object-storage URL when Immich keeps originals in S3. Follow it
# by hand rather than with curl -L: -L carries every custom header, the api key
# included, to whatever host the Location names. A redirect that stays on this
# server is re-requested with the key; anything else is refused, because the key
# must never leave server.url.
#
# Both callers need the same walk -- `fetch` for the photo, `check` for its
# probe, which used to accept only http 200 and therefore failed for every
# fullsize setup, blaming asset.view for a redirect. Bash returns one value, so
# the answer arrives in globals: DL_CODE the final status (the number curl
# printed), DL_RC curl's own exit status, DL_CTYPE / DL_CLEN from the final
# response's headers. What a status means is the caller's business; the three
# cases with no way forward -- off-host redirect, missing Location, a loop --
# die here.
DL_CODE="" DL_RC=0 DL_CTYPE="" DL_CLEN=""

download_asset() {
  local id=$1 out=$2
  local hdr target code rc loc next hops=0
  hdr=$(mktemp)
  target="$URL/api/assets/$id/thumbnail?size=$QUALITY"
  while :; do
    : > "$out"
    rc=0
    code=$("${CURL_BASE[@]}" --max-filesize "$ASSET_MAX_BYTES" -o "$out" -D "$hdr" -w '%{http_code}' "$target") || rc=$?
    # Only redirects are worth following; 404 and curl failures are answers.
    [[ $rc == 0 && $code == 30[1278] ]] || break
    loc=$(awk 'BEGIN{IGNORECASE=1} /^location:/ { sub(/^[^:]*:[[:space:]]*/,""); sub(/\r$/,""); print; exit }' "$hdr")
    if [[ -z $loc ]]; then
      rm -f "$out" "$hdr"
      die "download redirect for $id carries no Location"
    fi
    # Resolve before comparing: textual prefixes miss //host, userinfo and
    # dot-segment traversal. A root-relative path starts at the origin, not at
    # server.url's configured path. Never hand curl an unverified Location.
    if ! next=$(python3 - "$URL" "$target" "$loc" <<'PY'
import sys
from urllib.parse import urljoin, urlsplit

configured, current, location = sys.argv[1:]
try:
    origin = urlsplit(configured)
    resolved = urljoin(current, location)
    destination = urlsplit(resolved)
    safe = (destination.scheme == origin.scheme
            and destination.hostname == origin.hostname
            and destination.port == origin.port
            and destination.username is None and destination.password is None
            and origin.username is None and origin.password is None
            and destination.scheme in ('http', 'https'))
except ValueError:
    safe = False
if not safe:
    sys.exit(1)
print(resolved)
PY
    ); then
      rm -f "$out" "$hdr"
      die "refusing to follow the download redirect for $id to another host (${loc%%\?*}): the api key must not leave $URL"
    fi
    hops=$((hops + 1))
    if (( hops > 3 )); then
      rm -f "$out" "$hdr"
      die "download redirect loop for $id after $hops hops"
    fi
    target=$next
  done
  DL_CTYPE=$(awk 'BEGIN{IGNORECASE=1} /^content-type:/ { gsub(/\r/,""); print $2; exit }' "$hdr")
  DL_CLEN=$(awk 'BEGIN{IGNORECASE=1} /^content-length:/ { gsub(/\r/,""); print $2; exit }' "$hdr")
  rm -f "$hdr"
  DL_CODE=$code
  DL_RC=$rc
}

# Person references may be UUIDs or names. A UUID costs nothing extra:
# filter.personIds is covered by asset.read like any other filter. A name has to
# be looked up in /api/people, which is person.read — so a name fails loudly when
# that permission is missing instead of matching nobody and leaving the idle
# screen blank.
#
# The result lands in the global PERSON_IDS rather than being printed for the
# caller to read back through a pipe: `die` inside `mapfile -t x < <(resolve)`
# only ends the subshell, and the caller would carry on with an empty filter --
# that is, the whole library on an idle screen.
PERSON_IDS=()

resolve_people() {
  PERSON_IDS=()
  local count ref all_people="" looked=0
  count=$(jq 'length' <<<"$PEOPLE")
  (( count > 0 )) || return 0

  while IFS= read -r ref; do
    [[ -n $ref ]] || continue
    if is_uuid "$ref"; then
      PERSON_IDS+=("$ref")
      continue
    fi
    if (( looked == 0 )); then
      # One listing serves every name: the id is all the search needs.
      all_people=$(api_get '/api/people?size=1000') ||
        die "cannot list people: names in source.people need person.read (paste the person UUIDs instead, or add person.read to the key)"
      jq -e '((.people // .) | type) == "array"' <<<"$all_people" >/dev/null ||
        die "unexpected response from /api/people"
      looked=1
    fi
    local -a matched=()
    # Immich's own labels are not tidy: "Aunt Arlene " and "Skip " carry trailing
    # spaces, and people type "connie" when the cluster is "Connie". Compare
    # trimmed and case-insensitively, or the name silently matches nobody.
    mapfile -t matched < <(jq -r --arg n "$ref" '
      ($n | ascii_downcase | gsub("^\\s+|\\s+$"; "")) as $want
      | (.people // .)[]
      | select(.name != null and (.name | ascii_downcase | gsub("^\\s+|\\s+$"; "")) == $want)
      | .id' <<<"$all_people")
    # Several people can carry one name, exactly like albums: take every match.
    (( ${#matched[@]} > 0 )) ||
      die "person not found: $ref (unnamed faces have no name to match; use the UUID from that person's page in Immich)"
    PERSON_IDS+=("${matched[@]}")
  done <<<"$(jq -r '.[] | select(type == "string")' <<<"$PEOPLE")"
}

# ---------------------------------------------------------------- check

cmd_check() {
  printf 'server  %s\n' "$URL"
  local version
  version=$(api_get /api/server/version | jq -r '"\(.major).\(.minor).\(.patch)"') || die "cannot reach $URL"
  printf 'version %s\n' "$version"

  local albums
  if albums=$(api_get /api/albums); then
    printf 'albums  %s  (album.read ok)\n' "$(jq 'length' <<<"$albums")"
  elif (( $(jq 'length' <<<"$ALBUMS") > 0 )); then
    die "album.read missing or key rejected (source.albums is set)"
  else
    # Only source.albums needs it, so a people-only setup is not an error.
    printf 'albums  not readable  (album.read missing; only used by source.albums)\n'
  fi

  local one
  one=$(api_post /api/search/metadata '{"size":1,"type":"IMAGE"}') || die "asset.read missing"
  printf 'assets  readable  (asset.read ok)\n'

  local people_count
  people_count=$(jq 'length' <<<"$PEOPLE")
  if (( people_count > 0 )); then
    resolve_people
    printf 'people  %s selected  (asset.read ok)\n' "${#PERSON_IDS[@]}"
    # person.read may be missing (UUIDs do not need it), so the names are a
    # best-effort label on the id rather than the thing being tested.
    local pid found label names_json=""
    names_json=$(api_get '/api/people?size=1000' 2>/dev/null) || names_json=""
    for pid in "${PERSON_IDS[@]}"; do
      # A UUID that matches nothing is silently empty server-side, so this is the
      # only place a typo surfaces: filter on it alone and count the answer.
      found=$(api_post /api/search/metadata \
                "$(jq -cn --arg p "$pid" '{size:1, filter:{personIds:{any:[$p]}}}')" |
              jq -r '.assets.items | length') || found=unknown
      label=""
      if [[ -n $names_json ]]; then
        label=$(jq -r --arg p "$pid" \
          '(.people // .) | map(select(.id == $p) | .name) | .[0] // ""' <<<"$names_json" 2>/dev/null) || label=""
      fi
      [[ -n $label ]] && pid="$pid ($label)"
      if [[ $found == 0 ]]; then
        printf '        %s  no photos - check this UUID\n' "$pid"
      elif [[ $found == unknown ]]; then
        printf '        %s  could not test (search failed)\n' "$pid"
      else
        printf '        %s  photos found\n' "$pid"
      fi
    done
  fi

  local id
  id=$(jq -r '.assets.items[0].id // empty' <<<"$one")
  [[ -n $id ]] || die "no images in this library"

  local tmp
  tmp=$(mktemp)
  # The same walk `fetch` uses, redirects included. Immich answers a fullsize
  # request with a 302 to /original, so a bare "200 or nothing" test failed for
  # every fullsize setup and blamed asset.view for a redirect -- and accepting
  # the 302 alone would report green while fetch 403s, because the permission
  # belongs to the request after it.
  download_asset "$id" "$tmp"
  local bytes
  bytes=$(wc -c < "$tmp")
  rm -f "$tmp"
  if [[ $DL_CODE == 404 ]]; then
    die "no media for asset $id (Immich answered 404)"
  fi
  if (( DL_RC == 63 )); then
    die "thumbnail exceeds $(( ASSET_MAX_BYTES / 1048576 )) MiB transfer limit (curl exit 63)"
  fi
  if (( DL_RC != 0 )); then
    die "thumbnail fetch interrupted (curl exit $DL_RC)"
  fi
  if [[ $DL_CODE == 403 ]]; then
    if [[ $QUALITY == "fullsize" ]]; then
      die "thumbnail fetch failed (http 403) - fullsize needs asset.download on the key"
    fi
    die "thumbnail fetch failed (http 403) - asset.view may be missing"
  fi
  if [[ $DL_CODE != 200 ]]; then
    die "thumbnail fetch failed (http $DL_CODE)"
  fi
  if [[ $QUALITY == "fullsize" ]]; then
    printf 'images  %s bytes for one %s  (asset.view + asset.download ok)\n' "$bytes" "$QUALITY"
  else
    printf 'images  %s bytes for one %s  (asset.view ok)\n' "$bytes" "$QUALITY"
  fi
}

# ---------------------------------------------------------------- list

build_manifest() {
  local tmp_raw
  tmp_raw=$(mktemp)
  trap 'rm -f "$tmp_raw"' RETURN

  # Album references may be UUIDs or names; resolve names once through the album
  # list, then let the search endpoint page and filter in a single code path.
  local -a album_ids=()
  local album_count ref id all_albums
  album_count=$(jq 'length' <<<"$ALBUMS")
  if (( album_count > 0 )); then
    all_albums=$(api_get /api/albums)
    while IFS= read -r ref; do
      if is_uuid "$ref"; then
        album_ids+=("$ref")
      else
        # A name can match more than one album (Immich happily holds two called
        # "Camera"), and silently taking the first would hide half the photos:
        # add every match.
        mapfile -t matched < <(jq -r --arg n "$ref" '.[] | select(.albumName == $n) | .id' <<<"$all_albums")
        (( ${#matched[@]} > 0 )) || die "album not found: $ref"
        album_ids+=("${matched[@]}")
      fi
    done <<<"$(jq -r '.[]' <<<"$ALBUMS")"
  fi

  local filter_json="{}"
  local -a filter_parts=()
  if (( ${#album_ids[@]} > 0 )); then
    # `any` is the union: photos from any of the chosen albums. `all` would mean
    # "in every one of them", which is empty for two unrelated albums.
    filter_parts+=("$(printf '%s\n' "${album_ids[@]}" | jq -R . | jq -s -c 'unique | {albumIds:{any:.}}')")
  fi
  # People work the same way: one person, or photos of any of them together.
  resolve_people
  if (( ${#PERSON_IDS[@]} > 0 )); then
    filter_parts+=("$(printf '%s\n' "${PERSON_IDS[@]}" | jq -R . | jq -s -c 'unique | {personIds:{any:.}}')")
  fi
  # Separate keys in one filter are intersected by the server, so albums + people
  # means "these albums, of these people". Verified against a real Immich: an
  # album plus a person who is not in it returns nothing, not the album.
  if (( ${#filter_parts[@]} > 0 )); then
    filter_json=$(printf '%s\n' "${filter_parts[@]}" | jq -s -c 'add')
  fi

  # Two paging shapes, because Immich 3.2 moved to cursors: a `filter` object
  # cannot be combined with the deprecated `page` field (the server answers
  # "Deprecated field page cannot be combined with filter"), while the plain
  # whole-library query still works by page number.
  #
  # A page is believed when its JSON parses. The walk ends on count == 0 (page
  # mode) or a missing cursor — not on a short page, because the server has been
  # seen to return 672 items and then full pages after it. Immich sets `count`
  # to the number of assets in that same page, so comparing it against `items`
  # would prove nothing; the retry below exists for truncated JSON, which is what
  # a dropped connection actually looks like.
  #
  # The page cap is a runaway guard, not a limit anyone should reach: hitting it
  # fails the build instead of caching a prefix of the library.
  local body items count tries
  if [[ $filter_json != "{}" ]]; then
    # Album mode: cursor walk. `type` is left out — it is rejected alongside a
    # filter — and the jq pass below keeps only image mimetypes.
    local cursor="" next_cursor walk=0 finished=0
    while (( walk < 400 )); do
      walk=$((walk + 1))
      body=$(jq -cn --argjson f "$filter_json" --arg c "$cursor" \
        '{size:1000, filter:$f} + (if $c != "" then {cursor:$c} else {} end)')

      tries=0
      while :; do
        tries=$((tries + 1))
        page_json=$(api_post /api/search/metadata "$body") || page_json=""
        [[ -n $page_json ]] || page_json='{}'
        items=$(jq -er '.assets.items | length' <<<"$page_json" 2>/dev/null) || items=-1
        next_cursor=$(jq -r '.assets.nextCursor // empty' <<<"$page_json" 2>/dev/null) || next_cursor=""
        (( items >= 0 )) && break
        (( tries >= 3 )) && die "album page $walk failed after $tries attempts"
        sleep $(( tries * 2 ))
      done

      if (( items == 0 )); then finished=1; break; fi
      jq -c '.assets.items[] | {id, w: .width, h: .height, mime: .originalMimeType,
             type, date: .fileCreatedAt, name: .originalFileName}' <<<"$page_json" >> "$tmp_raw"
      if [[ -z $next_cursor ]]; then finished=1; break; fi
      cursor=$next_cursor
    done
    if (( finished == 0 )); then
      die "manifest hit the 400 page cap after $walk pages; refusing to cache a truncated list (narrow source.albums, source.people or the date window, or raise the cap in scripts/immich.sh)"
    fi
  else
    # Whole library: numbered pages, server-side IMAGE filter.
    local page=1 finished=0
    while (( page <= 400 )); do
      body=$(jq -cn --argjson p "$page" '{size:1000, page:$p, type:"IMAGE"}')

      tries=0
      while :; do
        tries=$((tries + 1))
        page_json=$(api_post /api/search/metadata "$body") || page_json=""
        [[ -n $page_json ]] || page_json='{}'
        count=$(jq -er '.assets.count' <<<"$page_json" 2>/dev/null) || count=-1
        items=$(jq -er '.assets.items | length' <<<"$page_json" 2>/dev/null) || items=-1
        (( count >= 0 && items >= 0 )) && break
        if (( tries >= 3 )); then
          die "page $page failed after $tries attempts (items=$items count=$count)"
        fi
        sleep $(( tries * 2 ))
      done

      if (( count == 0 )); then finished=1; break; fi
      jq -c '.assets.items[] | {id, w: .width, h: .height, mime: .originalMimeType,
             type, date: .fileCreatedAt, name: .originalFileName}' <<<"$page_json" >> "$tmp_raw"
      # A short-but-non-empty page is not the end: the server has been seen to
      # return 672 on one page and full pages after it, and treating that as the
      # last page silently dropped fifteen thousand photos.
      page=$((page + 1))
    done
    if (( finished == 0 )); then
      die "manifest hit the 400 page cap after $((page - 1)) pages; refusing to cache a truncated list (narrow source.albums, source.people or the date window, or raise the cap in scripts/immich.sh)"
    fi
  fi

  # Dedupe (an asset can sit in two albums), drop macOS AppleDouble stubs like
  # "._IMG_0109.jpg" (they carry no media and 404 on every fetch), drop anything
  # not a still, apply the date window, then order per config.
  jq -s \
     --argjson stills "$STILLS_ONLY" \
     --arg from "$FROM" --arg to "$TO" \
     --arg mode "$MODE" '
     [ .[] | select(.id != null) ]
     | unique_by(.id)
     | map(select((.name // "") | test("^\\.[_]") | not))
     | map(select(.mime != null and (.mime | startswith("image/"))))
     | if $stills then map(select(.type != "VIDEO")) else . end
     | map(select(($from == "") or (.date >= $from)))
     | map(select(($to   == "") or (.date <= ($to + "T23:59:59.999Z"))))
     | (if $mode == "newest" then sort_by(.date) | reverse
        elif $mode == "oldest" then sort_by(.date)
        else . end)
     | map({id, w, h, mime, date})' "$tmp_raw"
}

cmd_list() {
  local force=0
  [[ ${ARG:-} == "--force" ]] && force=1

  # Which photos the manifest should hold, so an edit to the source block
  # rebuilds now instead of after refresh_minutes.
  local sig age
  # The manifest is only valid for this origin and this selection.
  sig=$(printf '%s\n%s\n' "$ORIGIN" "$(jq -Sc '.config.source' <<<"$SNAP")" |
        sha256sum | cut -d' ' -f1)

  if (( ! force )) && [[ -s $MANIFEST && -s $MANIFEST_STAMP ]]; then
    age=$(( $(date +%s) - $(cat "$MANIFEST_STAMP") ))
    if (( age < REFRESH_MIN * 60 )) && [[ $(cat "$MANIFEST_SRC" 2>/dev/null) == "$sig" ]]; then
      cat "$MANIFEST"
      return 0
    fi
  fi

  local out tmp
  unlock_cache
  out=$(build_manifest) || die "manifest build failed"
  relock_cache
  # A person UUID that matches nothing (or belongs to someone whose photos are
  # all videos) reads exactly like a small library from here: an empty list and
  # a screensaver that never appears. Say it once per build.
  if (( $(jq 'length' <<<"$out") == 0 )) &&
     (( $(jq 'length' <<<"$ALBUMS") + $(jq 'length' <<<"$PEOPLE") > 0 )); then
    note "the source selection matched no photos: check source.albums / source.people ('immich.sh check' verifies each person)"
  fi
  tmp=$(mktemp "$MANIFEST.XXXXXX")
  printf '%s\n' "$out" > "$tmp"
  mv -f "$tmp" "$MANIFEST"
  date +%s > "$MANIFEST_STAMP"
  printf '%s\n' "$sig" > "$MANIFEST_SRC"
  printf '%s\n' "$out"
}

# ---------------------------------------------------------------- fetch

# content-type decides the extension: Qt derives the loader from it in some
# paths, and a .img file with no hint is the classic "image never appears" bug.
ext_for() {
  case $1 in
    image/jpeg | image/jpg) printf 'jpg' ;;
    image/webp) printf 'webp' ;;
    image/png) printf 'png' ;;
    image/avif) printf 'avif' ;;
    image/heic | image/heif) printf 'heic' ;;
    *) printf 'jpg' ;;
  esac
}

# Caption data for one asset: the photo's own date and where it was taken.
# Cached beside the image so a repeat visit costs nothing.
#
# The path is built from the asset id, not from the image path it sits next to:
# deriving it with ${1%.*} turned "<id>.caption.json" into
# "<id>.caption.caption.json" whenever the caller had been handed the caption by
# mistake, which is exactly the bug the cache-hit scan used to have.
emit_fetch() {
  local id=$1 path=$2 cap="$IMG_DIR/$1.caption.json" meta
  if [[ ! -s $cap ]]; then
    unlock_cache
    meta=$(api_get "/api/assets/$id" 2>/dev/null |
      jq -c '{date: (.fileCreatedAt // .localDateTime // ""),
              place: ([.exifInfo.city, .exifInfo.state, .exifInfo.country]
                      | map(select(. != null and . != "")) | join(", "))}' 2>/dev/null) || meta=""
    relock_cache
    [[ -n $meta ]] || meta='{"date":"","place":""}'
    printf '%s\n' "$meta" > "$cap"
    chmod 600 -- "$cap" 2>/dev/null || true
  fi
  printf '%s\n' "$path"
  cat "$cap"
}

cmd_fetch() {
  local id=${ARG:-}
  is_uuid "$id" || die "fetch needs a UUID asset id, got: $id"

  # Which cached files count as this photo. `-name "$id.*"` also matched
  # "<id>.caption.json", and then everything downstream went wrong: the caption
  # was printed as the image path (the QML guard rejects .json, so a perfectly
  # good photo counted as a failed fetch), the touch meant for the LRU landed on
  # the caption, and caption_json built "<id>.caption.caption.json". readdir
  # order decided whether a cached photo was usable at all.
  local -a img_match=()
  local ext
  for ext in jpg jpeg png webp avif heic heif; do
    img_match+=(-o -name "$id.$ext")
  done
  img_match=("${img_match[@]:1}")

  # Newest first: if a re-download once stored a different content type, two
  # files can exist for one id and the fresh one must win.
  local existing=""
  existing=$(find "$IMG_DIR" -maxdepth 1 -type f \( "${img_match[@]}" \) \
               -printf '%T@ %p\n' 2>/dev/null | sort -rn | sed -n '1p' | cut -d' ' -f2-)
  if [[ -n $existing && -s $existing ]]; then
    touch "$existing"   # LRU: usage is recency
    emit_fetch "$id" "$existing"
    return 0
  fi

  local tmp code ctype clen rc got
  tmp=$(mktemp "$IMG_DIR/.$id.XXXXXX")
  # curl's exit status is the only proof the transfer finished. -w still prints
  # 200 for a body cut short by --max-time or a dropped connection, and such a
  # file passed the size check and then stayed in the cache for good: a corrupt
  # photo, served as if it were a cache hit, forever.
  #
  # The redirect walk lives in download_asset, shared with `check`: fullsize is
  # answered with a redirect to the original, and the api key must never follow
  # it off server.url.
  unlock_cache
  download_asset "$id" "$tmp"
  code=$DL_CODE
  rc=$DL_RC
  ctype=$DL_CTYPE
  clen=$DL_CLEN

  # 404 first: it is an answer, not a failure, and curl exits 0 for it.
  if [[ $code == 404 ]]; then
    rm -f "$tmp"
    note "missing-media $id"
    exit 3
  fi
  if (( rc != 0 )); then
    rm -f "$tmp"
    if (( rc == 63 )); then
      die "download exceeds $(( ASSET_MAX_BYTES / 1048576 )) MiB transfer limit for $id (curl exit 63)"
    fi
    die "download interrupted for $id (curl exit $rc)"
  fi
  if [[ $code == 403 ]]; then
    rm -f "$tmp"
    if [[ $QUALITY == "fullsize" ]]; then
      die "download failed for $id (http 403) - fullsize needs asset.download on the key"
    fi
    die "download failed for $id (http 403) - asset.view is missing from the key"
  fi
  [[ $code == 200 ]] || { rm -f "$tmp"; die "download failed for $id (http $code)"; }
  [[ -n $ctype ]] || ctype=image/jpeg

  got=$(wc -c < "$tmp")
  # Belt and braces for a proxy that closes early without curl noticing.
  if [[ -n $clen ]] && (( got != clen )); then
    rm -f "$tmp"
    die "short read for $id ($got of $clen bytes)"
  fi
  # A JSON body or an empty file here means a permission or server problem, not
  # a photo; refuse rather than caching the error page as an image.
  if [[ $ctype != image/* ]] || (( got < 1024 )); then
    rm -f "$tmp"
    die "not an image ($ctype) for $id"
  fi

  local dest="$IMG_DIR/$id.$(ext_for "$ctype")"
  relock_cache "$tmp"
  mv -f "$tmp" "$dest"
  # A previous download with a different content type leaves a second file for
  # the same asset; keep the one that was just written.
  find "$IMG_DIR" -maxdepth 1 -type f \( "${img_match[@]}" \) ! -path "$dest" \
    -delete 2>/dev/null || true
  emit_fetch "$id" "$dest"
}

# ---------------------------------------------------------------- prune

cmd_prune() {
  local cap_bytes used
  cap_bytes=$(awk -v g="$MAX_GB" 'BEGIN { printf "%d", g * 1024 * 1024 * 1024 }')
  used=$(du -sb "$CACHE_DIR" 2>/dev/null | cut -f1)
  (( used > cap_bytes )) || { note "cache ok: $(( used / 1048576 )) MB / $(( cap_bytes / 1048576 )) MB"; return 0; }

  local removed=0
  # Oldest access first; touch-on-fetch above keeps this a real LRU.
  # Leading-dot names are another process's in-flight download. Deleting one does
  # not free its space while the writer holds the fd, yet `used` was decremented
  # by the apparent size anyway — so prune could stop early believing it was
  # under the cap — and the fetch it interrupted then failed for no good reason.
  # The origin reset has always skipped them; this scan did not.
  while IFS= read -r f; do
    (( used <= cap_bytes )) && break
    local sz
    sz=$(stat -c %s "$f")
    rm -f "$f"
    used=$(( used - sz ))
    removed=$((removed + 1))
  done < <(find "$IMG_DIR" -maxdepth 1 -type f ! -name '.*' -printf '%T@ %p\n' |
           sort -n | cut -d' ' -f2-)

  note "pruned $removed file(s); cache now $(( used / 1048576 )) MB / $(( cap_bytes / 1048576 )) MB"
}

# ---------------------------------------------------------------- catalog

# The two lists a person fills `source.albums` and `source.people` from. Kept
# here, not in the config tool, so there is one place that knows how to talk to
# Immich: the tool shells out and never sees the key.

cmd_albums() {
  local body
  body=$(api_get /api/albums) || die "cannot list albums - album.read is missing from the key"
  jq -e 'type == "array"' <<<"$body" >/dev/null || die "unexpected response from /api/albums"
  # Immich happily holds two albums with one name; the id is what the config
  # should carry, so both are listed and the count tells them apart.
  jq -c '[ .[] | {id, name: (.albumName // ""), count: (.assetCount // 0)} ]' <<<"$body"
}

cmd_people() {
  local body
  body=$(api_get '/api/people?size=1000') ||
    die "cannot list people - person.read is missing from the key (UUIDs still work without it)"
  jq -e '((.people // .) | type) == "array"' <<<"$body" >/dev/null || die "unexpected response from /api/people"
  # Unnamed clusters exist and are still selectable by UUID; the name is null
  # rather than "" so a caller can tell the two apart.
  jq -c '[ (.people // .)[] | {id, name: (.name // null), hidden: (.isHidden // false)} ]' <<<"$body"
}

case $CMD in
  check)  cmd_check ;;
  list)   cmd_list ;;
  fetch)  cmd_fetch ;;
  prune)  cmd_prune ;;
  albums) cmd_albums ;;
  people) cmd_people ;;
  *)      die "unknown command: $CMD" ;;
esac

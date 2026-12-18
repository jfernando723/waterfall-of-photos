"""The web server: the wall, the viewer's data, and the small copies behind them.

Design constraints that shaped this file:

  * Opening the address shows the Visible wall, with no sign-in: that is the
    point of it. Everything under Hidden/ needs the admin password, and that
    check is made here on every request, including every media file: knowing
    a hidden file's address is not enough to fetch it.
  * Media addresses contain a fingerprint of the content and the recipe
    version, and are served `immutable` for a year. Over a 275 ms link the
    cheapest request is the one never made: anything the phone has seen once
    costs nothing the second time.
  * Originals are never served. There is no route here that reads from the
    library of originals at all; this server only opens the small copies.
  * Files arrive two ways, and both need the admin password: through the
    import door on its own port (dav.py), for the machine this runs on, and
    from the admin page itself, in pieces (uploads.py), for a phone or laptop.
    Nothing else here adds, changes or removes a photo or video.
  * No JavaScript build step and no CDN: the page asks nobody else for anything.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import signal
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from flask import Flask, abort, jsonify, make_response, render_template, request, send_file

from . import PIPELINE, __version__, auth, config, dav, library, media, uploads
from .worker import worker

app = Flask(__name__)
app.json.sort_keys = False
app.config["TEMPLATES_AUTO_RELOAD"] = True      # one page; a stat per request is nothing
# Nothing this server is sent is larger than a password or a tag, with one
# exception: a piece of a file the admin is uploading from the page, and the
# route that takes those raises its own ceiling once it knows who is asking.
MAX_BODY = 64 * 1024
app.config["MAX_CONTENT_LENGTH"] = MAX_BODY

# What the one page may load: its own files, and the tiny blurred placeholders
# that travel inside the feed as data. Nothing from anywhere else, no inline
# script, and no other site may put this one in a frame. The map's library
# draws its symbols from images it makes itself (blob:); the map itself comes
# through the page's own address (/map/, relayed below), never from another.
CSP = ("default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")

YEAR = 31536000
_KEY = re.compile(r"^[0-9a-f]{24}$")
# A photo's three sizes; for a Live Photo shown by a moment of its clip, the
# three sizes of that moment, in a folder named for what is in it.
_PHOTO = re.compile(r"^(k-[0-9a-f]{12}/)?[tml]\.webp$")
_PREVIEW = "p.mp4"
_LIVE = "live.mp4"                   # the moving half of a Live Photo, made for playing.
                                     # The camera's own clip kept beside it is never served.
_RUNG = re.compile(r"^v/(\d{3,4})\.(m3u8|m4s)$")


# --------------------------------------------------------------- who is it --

def role() -> str | None:
    """'admin', 'viewer' or None.

    With no viewer password set, everyone who can reach the address is a
    viewer without signing in. That is the normal arrangement.
    """
    proved = auth.role_of(request.cookies.get(auth.COOKIE))
    if proved:
        return proved
    if auth.is_configured() and not auth.has_viewer():
        return "viewer"
    return None


def need(minimum: str):
    """Decorator: refuse unless the visitor has at least this role."""
    def wrap(fn):
        def inner(*args, **kwargs):
            have = role()
            if have is None:
                return jsonify(error="Please sign in."), 401
            if minimum == "admin" and have != "admin":
                return jsonify(error="That needs the admin password."), 403
            # Anything that changes state must come from our own page. A custom
            # header cannot be sent by another site's form or image tag.
            if request.method != "GET" and request.headers.get("X-Waterfall") != "1":
                return jsonify(error="Bad request."), 400
            return fn(*args, **kwargs)
        inner.__name__ = fn.__name__
        return inner
    return wrap


def _realm() -> str:
    """Which root a request is about. Asking for the hidden one without the
    admin password is refused here, once, for every route that takes it."""
    realm = request.args.get("realm", "visible")
    if realm not in config.REALMS:
        abort(400)
    if realm == "hidden" and role() != "admin":
        abort(403)
    return realm


def _set_cookie(response, token: str | None):
    if token is None:
        response.delete_cookie(auth.COOKIE)
    else:
        # `secure` follows the request: over plain http (a home network, a VPN)
        # a Secure cookie would never be sent back. Behind a proxy that adds
        # https, set WATERFALL_TRUSTED_PROXY so this server knows it.
        response.set_cookie(auth.COOKIE, token, max_age=auth.MAX_AGE, httponly=True,
                            samesite="Lax", secure=request.is_secure)
    return response


# -------------------------------------------------------------------- shell --

def _asset_version() -> str:
    """Changes whenever a static file does, so a phone never runs stale code.
    The folders inside too: the map's library is one of them, and its parts
    must never be one version's and another's."""
    newest = 0.0
    static = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    for folder, _, names in os.walk(static):
        for name in names:
            newest = max(newest, os.path.getmtime(os.path.join(folder, name)))
    return f"{__version__}-{int(newest)}"


@app.get("/")
def index():
    response = make_response(render_template("index.html", v=_asset_version()))
    response.headers["Cache-Control"] = "no-cache"
    return response


# Waterfall's icon (drawn by scripts/make-icons.py): in a browser's tab, on its
# new-tab page, and on an iPhone's or iPad's Home Screen. Browsers and phones
# ask for these addresses by themselves, before or without reading the page,
# so they answer to anyone: an icon says nothing about the library.
ICONS = {"favicon.ico": "image/vnd.microsoft.icon",
         "apple-touch-icon.png": "image/png", "apple-touch-icon-precomposed.png": "image/png"}
ICON_DAY = 86400


@app.get("/favicon.ico")
@app.get("/apple-touch-icon.png")
@app.get("/apple-touch-icon-precomposed.png")
def icon():
    name = request.path.lstrip("/")
    path = os.path.join(app.static_folder, "apple-touch-icon.png" if name.startswith("apple") else name)
    response = send_file(path, mimetype=ICONS[name], max_age=ICON_DAY)
    response.headers["Cache-Control"] = f"public, max-age={ICON_DAY}"
    return response


@app.get("/manifest.webmanifest")
def manifest():
    """What a phone or Chrome needs to put Waterfall on a home screen or in a
    list of apps: its name, its icon and its colours. Opened from there it fills
    the screen, as on an iPhone (apple-mobile-web-app-capable in the page)."""
    v = _asset_version()
    body = {"name": "Waterfall", "short_name": "Waterfall", "start_url": "/", "scope": "/",
            "display": "standalone", "background_color": "#0b0b0d", "theme_color": "#0b0b0d",
            "icons": [{"src": f"/static/icon-192.png?v={v}", "sizes": "192x192", "type": "image/png"},
                      {"src": f"/static/icon-512.png?v={v}", "sizes": "512x512", "type": "image/png"},
                      {"src": f"/static/icon.svg?v={v}", "sizes": "any", "type": "image/svg+xml"}]}
    response = make_response(json.dumps(body))
    response.headers["Content-Type"] = "application/manifest+json"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/healthz")
def healthz():
    """Proves the index opens and answers, not merely that a process is up.

    Anyone can ask, so it says how much is in the library only to the admin:
    the counts cover both walls, and how much is on the Hidden one is nobody
    else's to know. Nor does a failure explain itself to a stranger.
    """
    try:
        c = library.counts()
        found = {"ok": True, "version": __version__}
        if role() == "admin":
            found.update(ready=c["ready"], waiting=c["waiting"])
        return jsonify(found)
    except Exception:
        return jsonify(ok=False), 500


@app.get("/api/me")
def me():
    have = role()
    return jsonify(configured=auth.is_configured(), role=have, admin=have == "admin",
                   has_viewer=auth.has_viewer(), version=__version__, pipeline=PIPELINE,
                   map=bool(config.MAP_URL),
                   build=_asset_version(),
                   simulated=config.SIMULATE_LINK or None, admin_idle=config.ADMIN_IDLE,
                   admin_left=auth.admin_seconds_left(request.cookies.get(auth.COOKIE)))


@app.post("/api/setup")
def setup():
    """First visit only: choose the admin password. Refused forever after."""
    if auth.is_configured():
        return jsonify(error="Waterfall is already set up."), 409
    if request.headers.get("X-Waterfall") != "1":
        return jsonify(error="Bad request."), 400
    body = request.get_json(silent=True) or {}
    try:
        auth.set_passwords(str(body.get("admin") or ""), None)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return _set_cookie(jsonify(role="admin"), auth.issue("admin"))


@app.post("/api/login")
def login():
    if request.headers.get("X-Waterfall") != "1":
        return jsonify(error="Bad request."), 400
    address = request.remote_addr or "?"
    wait = auth.throttled(address)
    if wait:
        return jsonify(error=f"Too many wrong passwords. Try again in {wait} seconds."), 429
    body = request.get_json(silent=True) or {}
    found = auth.check(str(body.get("password") or ""), address)
    if not found:
        return jsonify(error="That password is not right."), 401
    return _set_cookie(jsonify(role=found), auth.issue(found))


@app.post("/api/logout")
def logout():
    if request.headers.get("X-Waterfall") != "1":
        return jsonify(error="Bad request."), 400
    return _set_cookie(jsonify(ok=True), None)


# --------------------------------------------------------------------- feed --

@app.get("/api/sections")
@need("viewer")
def api_sections():
    realm = _realm()
    return jsonify(sections=library.sections(realm), totals=library.totals(realm),
                   tags=library.tag_list(realm))


@app.get("/api/feed")
@need("viewer")
def api_feed():
    args = request.args
    limit = max(1, min(args.get("limit", 40, type=int), 100))
    place = args.get("place") or None
    ids = _ids(args.get("ids"))
    offset = max(0, args.get("offset", 0, type=int))
    items = library.feed(_realm(), args.get("section", type=int), args.get("order", "shuffle"),
                         args.get("seed", 1, type=int), offset, limit, args.get("kind", "all"),
                         args.get("tag") or None, place, ids)
    out = {"items": items, "more": len(items) == limit}
    if place and not offset:
        out["totals"] = library.place_totals(_realm(), place)    # an album by town: how many, for its title
    return jsonify(out)


def _ids(text: str | None) -> list[int] | None:
    """The photos under one marker of the map, as the page sends them, a page at a
    time: "12,40,41". Only ever those of the wall asked for (library._wall)."""
    if text is None:
        return None
    try:
        return [int(v) for v in text.split(",") if v.strip()][:library.MAX_IDS]
    except ValueError:
        abort(400)


# ---------------------------------------------------------------------- map --
#
# Waterfall's map (README.md, "The map"). The page draws it with MapLibre (in
# static/vendor/maplibre) from the map server at config.MAP_URL, which answers
# the paths in _MAP_PATH (a style, its tiles, fonts and symbols), but never asks
# that server anything itself: everything goes through /map/ below, so the
# page's policy stays "this address only", a phone away from home needs to
# reach nothing but Waterfall, and the map server is told only which tiles are
# being looked at, never anything about the photos.

_MAP_PATH = re.compile(r"^(styles/(light|dark)\.json|tiles/osm\.json|tiles/osm/\d{1,2}/\d{1,6}/\d{1,6}\.mvt"
                       r"|fonts/[A-Za-z0-9 ,\-]{1,160}/\d{1,5}-\d{1,5}\.pbf|sprites/(light|dark)(@2x)?\.(json|png))$")
_MAP_KEEP = ("Cache-Control", "ETag", "Vary")
# What each kind of address is, said here and never taken from the map server,
# so that nothing it sends can be a page served from Waterfall's own address.
_MAP_TYPES = {".json": "application/json", ".mvt": "application/vnd.mapbox-vector-tile",
              ".pbf": "application/x-protobuf", ".png": "image/png"}
MAP_MAX = 8 * 1024 * 1024             # no tile, style or glyph range comes near this
MAP_REST = 20                         # seconds the relay stops asking a map server that did not answer
_map_down = {"until": 0.0}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None                   # the map server answers itself, or not at all


# No proxies from the environment and no redirects: only ever the address configured.
_map_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


@app.get("/map/<path:path>")
@need("viewer")
def map_relay(path: str):
    if not config.MAP_URL or not _MAP_PATH.match(path):
        abort(404)
    url = f"{config.MAP_URL}/{urllib.parse.quote(path)}"
    version = request.args.get("v", "")
    if re.fullmatch(r"[0-9]{1,12}", version):
        url += f"?v={version}"
    headers = {"Accept-Encoding": "gzip", "User-Agent": f"Waterfall/{__version__}",
               # So that every address in a style or TileJSON comes back through here.
               "X-Forwarded-Proto": request.scheme, "X-Forwarded-Host": request.host,
               "X-Forwarded-Prefix": "/map"}
    if request.headers.get("If-None-Match"):
        headers["If-None-Match"] = request.headers["If-None-Match"][:200]
    # A map server that is off would hold one of the threads that send the
    # photos for the whole of a wait, for every tile on the screen. After one
    # such wait, the relay says so at once for a little while instead.
    if time.time() < _map_down["until"]:
        return jsonify(error="The map is not answering."), 502
    try:
        with _map_opener.open(urllib.request.Request(url, headers=headers), timeout=10) as upstream:
            status, got, body = upstream.status, upstream.headers, upstream.read(MAP_MAX + 1)
    except urllib.error.HTTPError as exc:
        status, got, body = exc.code, exc.headers, b""
    except (OSError, ValueError):
        _map_down["until"] = time.time() + MAP_REST
        return jsonify(error="The map is not answering."), 502
    if len(body) > MAP_MAX:
        return jsonify(error="The map sent too much."), 502
    if status not in (200, 204, 304):
        return jsonify(error="Not on the map."), 404 if status == 404 else 502
    packed = (got.get("Content-Encoding") or "").strip().lower()
    if packed not in ("", "gzip"):
        return jsonify(error="The map sent something unreadable."), 502
    if packed and "gzip" not in request.headers.get("Accept-Encoding", ""):
        try:
            body = gzip.decompress(body)
        except (OSError, EOFError):
            return jsonify(error="The map sent something unreadable."), 502
        packed = ""
    response = make_response(body, status)
    response.headers["Content-Type"] = _MAP_TYPES[os.path.splitext(path)[1]]
    if packed:
        response.headers["Content-Encoding"] = packed
    for name in _MAP_KEEP:
        if got.get(name):
            response.headers[name] = got[name]
    return response


@app.get("/api/map")
@need("viewer")
def api_map():
    """Every photo and video with a position, of the wall as it is being looked at."""
    if not config.MAP_URL:
        return jsonify(error="No map is set up."), 404
    args = request.args
    return jsonify(library.map_points(_realm(), args.get("section", type=int), args.get("kind", "all"),
                                      args.get("tag") or None, args.get("place") or None))


_map_seen: dict = {"at": 0.0, "value": None}


def map_status() -> dict | None:
    """For the admin's Library list: is the map server there, and which map is it serving?
    Asked at most once a minute."""
    if not config.MAP_URL:
        return None
    now = time.time()
    if _map_seen["value"] is not None and now - _map_seen["at"] < 60:
        return _map_seen["value"]
    _map_seen["at"] = now               # the menu asks every few seconds: one question at a time
    value = {"ok": False, "address": config.MAP_URL}
    try:
        request_ = urllib.request.Request(f"{config.MAP_URL}/healthz", headers={"User-Agent": f"Waterfall/{__version__}"})
        with _map_opener.open(request_, timeout=4) as r:
            body = json.loads(r.read(65536) or b"{}")
        value.update(ok=bool(body.get("ok")), build=body.get("build"), error=body.get("error"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read(65536) or b"{}")
        except ValueError:
            body = {}
        value.update(error=body.get("error") or f"it answered {exc.code}")
    except (OSError, ValueError) as exc:
        value.update(error=f"not reachable ({type(exc).__name__})")
    _map_seen.update(at=now, value=value)
    return value


@app.get("/api/item/<int:item_id>")
@need("viewer")
def api_item(item_id: int):
    found = library.item(item_id, allow_hidden=role() == "admin")
    if not found:
        return jsonify(error="Not found."), 404
    # Its town ("place") comes with it, from library.item.
    if role() == "admin":
        found["suggest"] = library.tag_suggestions(found["realm"])
    return jsonify(found)


# -------------------------------------------------------------------- media --

def _master_playlist(info: dict, minimum: int, bandwidth: int) -> str:
    """The list of video sizes offered to this phone, for this viewing.

    This is where "minimum quality" and "match the link speed" both live:

      * sizes below the chosen minimum are simply not offered, so the player
        waits for a better one rather than dropping to a worse one;
      * the size listed FIRST is the one the player starts on, so it is chosen
        from the speed the phone has just measured instead of always starting
        at the bottom and climbing.

    After that the phone's own player keeps measuring and switches by itself.
    """
    rungs = info.get("rungs") or []
    offered = [r for r in rungs if min(r["w"], r["h"]) >= minimum] or rungs[-1:]
    fits = [r for r in offered if r["peak"] <= bandwidth * 0.7]
    first = fits[-1] if fits else offered[0]
    ordered = [first] + [r for r in offered if r is not first]
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for r in ordered:
        lines.append(f'#EXT-X-STREAM-INF:BANDWIDTH={max(r["peak"], r["avg"])},'
                     f'AVERAGE-BANDWIDTH={r["avg"]},RESOLUTION={r["w"]}x{r["h"]},'
                     f'CODECS="{r["codecs"]}"')
        lines.append(f'{r["name"]}.m3u8')
    return "\n".join(lines) + "\n"


@app.get("/m/<int:pipeline>/<key>/<path:name>")
def media_file(pipeline: int, key: str, name: str):
    have = role()
    if have is None:
        abort(401)
    if pipeline != PIPELINE or not _KEY.match(key):
        abort(404)
    row = library.find_ready_by_key(key, allow_hidden=have == "admin")
    if row is None:
        abort(404)

    if name == "v/master.m3u8":
        text = _master_playlist(json.loads(row["info"] or "{}"),
                                request.args.get("min", 0, type=int),
                                request.args.get("bw", 2_000_000, type=int))
        response = make_response(text)
        response.headers["Content-Type"] = "application/vnd.apple.mpegurl"
        response.headers["Cache-Control"] = "private, max-age=3600"
        return response

    if _PHOTO.match(name):
        mimetype = "image/webp"
    elif name in (_PREVIEW, _LIVE):
        mimetype = "video/mp4"
    elif _RUNG.match(name):
        mimetype = "application/vnd.apple.mpegurl" if name.endswith(".m3u8") else "video/mp4"
    else:
        abort(404)
    path = os.path.join(media.deriv_dir(key), name)
    if not os.path.isfile(path):
        abort(404)
    # conditional=True is what makes byte-range requests work, and a video
    # player on an iPhone will not play anything served without them.
    response = send_file(path, mimetype=mimetype, conditional=True)
    response.headers["Cache-Control"] = f"private, max-age={YEAR}, immutable"
    return response


# -------------------------------------------------------------------- admin --

@app.get("/api/admin/status")
@need("admin")
def admin_status():
    c = library.counts()
    w = worker.snapshot()
    eta = None
    if w.get("video_bytes_per_second") and c["video_bytes_waiting"]:
        eta = int(c["video_bytes_waiting"] / w["video_bytes_per_second"])
    try:
        disk = shutil.disk_usage(config.DATA_DIR)
        storage = {"free": disk.free, "total": disk.total, "copies": c["copy_bytes"],
                   "awaiting": c["original_bytes"]}
    except OSError:
        storage = None
    return jsonify(counts=c, worker=w, eta_seconds=eta, failures=library.failures(),
                   storage=storage, import_port=config.DAV_PORT,
                   hardware=media.hardware_report(), keeps_originals=config.KEEP_ORIGINALS,
                   upload_piece=uploads.PIECE, map=map_status(),
                   tools={"ffmpeg": bool(config.FFMPEG), "exiftool": bool(config.EXIFTOOL),
                          "heic": media.HEIC_OK})


@app.post("/api/admin/rescan")
@need("admin")
def admin_rescan():
    """Look at the folders again. With `check`, which the button on the admin
    page sends, also look at the small copies of everything already finished;
    the look an upload asks for when it ends does not."""
    worker.rescan_now(check=bool((request.get_json(silent=True) or {}).get("check")))
    return jsonify(ok=True)


@app.post("/api/admin/retry")
@need("admin")
def admin_retry():
    n = library.retry_failed()
    worker.rescan_now()
    return jsonify(ok=True, retried=n)


@app.post("/api/admin/touch")
@need("admin")
def admin_touch():
    """The admin is still here: the page says so when it is touched, and the
    sign-in is renewed. Nothing else renews it, so a page left open, or one
    quietly asking for the library's status, lapses like any other."""
    return _set_cookie(jsonify(ok=True, admin_left=config.ADMIN_IDLE), auth.issue("admin"))


@app.post("/api/admin/upload-ticket")
@need("admin")
def admin_upload_ticket():
    """Leave to go on uploading after the admin's sign-in has lapsed."""
    return jsonify(ticket=auth.issue_ticket())


@app.post("/api/admin/upload")
def admin_upload():
    """One piece of one file, sent by the admin page from a phone or a laptop.
    The pieces are put together, and the rules enforced, in uploads.py. It is
    open to the admin, and to a ticket the admin's page was given when the
    upload began."""
    if request.headers.get("X-Waterfall") != "1":
        return jsonify(error="Bad request."), 400
    if role() != "admin" and not auth.ticket_ok(request.headers.get("X-Upload-Ticket")):
        return jsonify(error="That needs the admin password."), 403
    request.max_content_length = uploads.PIECE
    head = request.headers
    try:
        result = uploads.receive(
            request.args.get("realm", ""), urllib.parse.unquote(head.get("X-Upload-Path", "")),
            head.get("X-Upload-Id", ""), int(head.get("X-Upload-Offset", "-1")),
            int(head.get("X-Upload-Total", "0")), request.get_data(cache=False),
            float(head.get("X-Upload-Modified") or 0) or None)
    except uploads.Refused as no:
        return jsonify(error=no.message), no.status
    except ValueError:
        return jsonify(error="Bad request."), 400
    except OSError as exc:
        return jsonify(error=exc.strerror or "The file could not be kept."), 507 if exc.errno == 28 else 500
    if result["done"] and not result.get("skipped"):
        worker.rescan_soon()
    answer = jsonify(result)
    if head.get("X-Upload-Close") == "1":
        # The page asks for the connection to be closed once this is answered:
        # it has had a piece taken and answered and never been told (app.js,
        # "How carefully pieces are sent"). An answer with no length given is
        # one the server ends by closing the connection.
        answer = app.response_class(iter([answer.get_data()]), mimetype="application/json")
        answer.direct_passthrough = True
    return answer


@app.post("/api/admin/tag")
@need("admin")
def admin_tag():
    """Add or remove a tag on one item. A tag puts the item in another
    category as well as its own folder; the file is not copied or touched."""
    body = request.get_json(silent=True) or {}
    try:
        now = library.set_tag(int(body.get("id") or 0), body.get("tag"), bool(body.get("on")))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    if now is None:
        return jsonify(error="Not found."), 404
    return jsonify(tags=now)


@app.get("/api/admin/key-photo/<int:item_id>")
@need("admin")
def admin_key_photo_choices(item_id: int):
    """The moments a Live Photo's key photo can be chosen from."""
    try:
        found = library.key_photo_choices(item_id)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except media.MediaError as exc:
        return jsonify(error=str(exc)), 500
    if found is None:
        return jsonify(error="Not found."), 404
    return jsonify(found)


@app.post("/api/admin/key-photo")
@need("admin")
def admin_key_photo():
    """Show a Live Photo by one moment of its clip, or (frame: null) by its
    still again. Nothing of the still's own copies changes either way."""
    body = request.get_json(silent=True) or {}
    item_id, frame = body.get("id"), body.get("frame")
    if type(item_id) is not int or (frame is not None and type(frame) is not int):
        return jsonify(error="Bad request."), 400
    try:
        now = library.choose_key_photo(item_id, frame)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except media.MediaError as exc:
        return jsonify(error=str(exc)), 500
    if now is None:
        return jsonify(error="Not found."), 404
    return jsonify(now)


@app.post("/api/admin/passwords")
@need("admin")
def admin_passwords():
    body = request.get_json(silent=True) or {}
    try:
        auth.set_passwords(str(body["admin"]) if body.get("admin") else None,
                           str(body["viewer"]) if body.get("viewer") else None,
                           clear_viewer=bool(body.get("clear_viewer")))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    # Every old session just stopped working, including this one: renew it.
    return _set_cookie(jsonify(ok=True, has_viewer=auth.has_viewer()), auth.issue("admin"))


# ------------------------------------------------------------------ plumbing --

@app.after_request
def finish(response):
    # Compress the feed and the page's own code; never media (already compressed).
    kind = response.mimetype or ""
    if (response.status_code == 200 and not response.direct_passthrough
            and (kind.startswith("text/") or kind in ("application/json", "application/javascript"))
            and "gzip" in request.headers.get("Accept-Encoding", "")
            and "Content-Encoding" not in response.headers):
        body = response.get_data()
        if len(body) > 800:
            response.set_data(gzip.compress(body, 6))
            response.headers["Content-Encoding"] = "gzip"
            response.headers.add("Vary", "Accept-Encoding")
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    if kind == "text/html":
        response.headers["Content-Security-Policy"] = CSP
    return response


class SlowLink:
    """Development only: make localhost feel like a slow link a long way off.

    Every request waits one round trip before its first byte, and all responses
    share one bandwidth budget, as they would share one satellite uplink. It is
    an approximation (it does not model TCP slow start), but it is enough to
    tell whether preloading and size selection are doing their jobs.
    """

    def __init__(self, inner, delay_ms: float, mb_per_s: float):
        self.inner, self.delay, self.rate = inner, delay_ms / 1000, mb_per_s * 1_000_000
        self.lock, self.free_at = threading.Lock(), 0.0

    def _spend(self, n: int) -> None:
        with self.lock:
            start = max(time.time(), self.free_at)
            self.free_at = start + n / self.rate
            wait = self.free_at - time.time()
        if wait > 0:
            time.sleep(wait)

    def __call__(self, environ, start_response):
        time.sleep(self.delay)
        body = self.inner(environ, start_response)

        def paced():
            try:
                for chunk in body:
                    for i in range(0, len(chunk), 16384):
                        piece = chunk[i:i + 16384]
                        self._spend(len(piece))
                        yield piece
            finally:
                close = getattr(body, "close", None)
                if close:
                    close()
        return paced()


def serve_options() -> dict:
    """How the web server is started. Kept apart from main() so it can be tested."""
    options = {"host": config.BIND, "port": config.PORT, "ident": "waterfall",
               # A phone opens up to six connections; a few more threads than
               # that keeps thumbnails flowing while a video segment is sent.
               "threads": 12,
               # Refused from the request's own headers, before any of an
               # oversized body has been read or kept. The ceiling is one piece
               # of an upload: the server reads a whole request before it can
               # ask who sent it, so this much can be sent by anyone, and the
               # number of connections is what bounds the total.
               "max_request_body_size": uploads.PIECE + MAX_BODY,
               "connection_limit": 48}
    if config.TRUSTED_PROXY:
        # Behind a reverse proxy every visitor arrives from the proxy's address
        # and over plain http. Believing the proxy's word on who it is passing
        # on, and how they reached it, keeps the wrong-password limit per
        # visitor and marks the sign-in cookie https-only. The same headers
        # from anyone else are thrown away.
        options.update(trusted_proxy=config.TRUSTED_PROXY, trusted_proxy_count=1,
                       trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"},
                       clear_untrusted_proxy_headers=True)
    return options


def _allow_open_files(wanted: int = 4096) -> None:
    """The import door may hold several hundred connections waiting their
    turn, and each is an open file. Raise this process's own limit as far as
    it is allowed to, so that a bulk copy cannot run it out."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = wanted if hard == resource.RLIM_INFINITY else min(wanted, hard)
        if soft != resource.RLIM_INFINITY and soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ImportError, ValueError, OSError):
        pass


def main() -> None:
    from waitress import serve
    _allow_open_files()
    config.ensure_roots()
    library.connect()
    requeued = library.requeue_after_recipe_change()
    if requeued:
        print(f"  recipe changed: {requeued} items will be brought up to date", flush=True)
    auth.seed_from_environment()

    def shut_down(signum, _frame):
        # `docker stop` sends SIGTERM. Take the running conversion down with us;
        # its item stays queued and is redone cleanly on the next start.
        worker.stop()
        media.stop_conversions()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shut_down)
    signal.signal(signal.SIGINT, shut_down)
    # WATERFALL_WORKER=0 serves an existing library without converting anything
    # or opening the import door: for a second development instance sharing
    # one data folder.
    if os.environ.get("WATERFALL_WORKER", "1") != "0":
        worker.start()
        dav.serve(on_change=worker.rescan_soon)
        print(f"  import door on port {config.DAV_PORT} ({config.DAV_BIND})", flush=True)
    wsgi = app
    if config.SIMULATE_LINK:
        delay, rate = (float(x) for x in config.SIMULATE_LINK.split(","))
        wsgi = SlowLink(app, delay, rate)
        print(f"  SIMULATED LINK: {delay:.0f} ms, {rate} MB/s -- development only", flush=True)
    print(f"Waterfall {__version__} on port {config.PORT}  data={config.DATA_DIR}", flush=True)
    serve(wsgi, **serve_options())


if __name__ == "__main__":
    main()

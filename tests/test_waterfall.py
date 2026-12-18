"""Tests for Waterfall. Run from the Waterfall folder:

    .venv/bin/python -m unittest discover -s tests          (from a checkout)
    python -m unittest discover -s tests                    (inside the image)

They generate their own stand-in media (see fixtures.py), convert it with
whatever ffmpeg the machine has, and then ask the questions that matter:

  * Does converting leave every original byte-for-byte untouched?
  * Can anything under Hidden/ be reached without the admin password, by any
    route: the feed, a section, a tag, an item, or a media file's own address?
  * Does the import door keep a client inside the two roots, and does a file
    only appear once it has arrived completely?
  * Does an iPhone-style file -- HEIC, portrait, 4K-shaped, HDR -- come out
    upright, tone-mapped and in every size?
  * Does it hold up against someone who is not a friend: guessing passwords in
    bursts, lying about the size of an upload, opening connections and leaving
    them, or handing it a file that tells the converter to go and fetch things?

The Dockerfile runs this same file while the image is being built, so an image
whose converter is broken cannot be produced at all.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import http.server
import inspect
import io
import json
import math
import os
import re
import resource
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock
import warnings
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from waterfall import PIPELINE, auth, config, dav, library, media, places, uploads  # noqa: E402
from tests import fixtures  # noqa: E402

ROOT = tempfile.mkdtemp(prefix="waterfall-test-")
MEDIA = os.path.join(ROOT, "media")
DATA = os.path.join(ROOT, "data")
PROOF: dict = {}       # what setUpModule observed while converting
ADMIN, VIEWER = "admin-secret", "viewer-secret"


def point_at(data_dir: str, media_dir: str = MEDIA) -> None:
    """Aim the package at a scratch library instead of the real one."""
    library.close()
    auth.forget_cached()
    config.MEDIA_DIR = media_dir
    config.DATA_DIR = data_dir
    config.DB_PATH = os.path.join(data_dir, "waterfall.db")
    config.DERIV_DIR = os.path.join(data_dir, "d")
    config.ensure_roots()


def convert_everything() -> dict:
    library.scan()
    tally: dict = {}
    while True:
        todo = library.pending()
        if not todo:
            return tally
        for row in todo:
            status = library.convert(row)
            tally[status] = tally.get(status, 0) + 1


def tree_state(root: str) -> dict:
    """Every file under root -> (sha256, size, mtime). The whole truth about a folder."""
    state = {}
    for folder, _, files in os.walk(root):
        for name in files:
            path = os.path.join(folder, name)
            with open(path, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            st = os.stat(path)
            state[os.path.relpath(path, root)] = (digest, st.st_size, st.st_mtime_ns)
    return state


def ids(realm: str, **kw) -> list[int]:
    return [i["id"] for i in library.feed(realm, kw.get("section"), kw.get("order", "new"), 1, 0, 100,
                                          kw.get("kind", "all"), kw.get("tag"))]


def item_named(name: str, hidden_ok: bool = True) -> dict:
    row = library.connect().execute("SELECT id FROM items WHERE name=?", (name,)).fetchone()
    return library.item(row["id"], allow_hidden=hidden_ok)


def section_ids(realm: str) -> dict:
    return {s["path"]: s["id"] for s in library.sections(realm)}


def setUpModule():
    # One small library for the whole module: making video is the slow part.
    f, v, h = fixtures, os.path.join(MEDIA, "Visible"), os.path.join(MEDIA, "Hidden")
    f.photo(os.path.join(v, "Travel/Norway/IMG_0001.HEIC"), 1512, 2016, "N1",
            when="2024:06:01 10:00:00", gps=(59.91, 10.75))
    f.photo(os.path.join(v, "Travel/Norway/IMG_0002.jpg"), 2016, 1512, "N2", when="2024:06:02 10:00:00")
    f.photo(os.path.join(v, "Travel/Japan/IMG_0003.HEIC"), 2016, 1512, "J1", when="2023:03:01 09:00:00")
    f.photo(os.path.join(v, "Family/IMG_0004.HEIC"), 1512, 2016, "F1", when="2025:01:05 12:00:00")
    f.photo(os.path.join(v, "IMG_0006.jpg"), 1200, 900, "loose", when="2020:01:01 00:00:00")
    # Stored sideways with an orientation flag, as a phone held upright does.
    f.photo(os.path.join(v, "Family/IMG_0007.jpg"), 1600, 1200, "rot", orientation=6,
            when="2025:01:06 12:00:00")
    f.video(os.path.join(v, "Family/IMG_0008.mp4"), 1280, 720, 5)
    # The iPhone case in miniature: HEVC, 10-bit, HLG, portrait via rotation flag, 60 fps.
    f.video(os.path.join(v, "Travel/Japan/IMG_0009.MOV"), 1920, 1080, 3, fps=60, hdr=True, rotate=90)
    # A Live Photo pair.
    f.photo(os.path.join(v, "Family/IMG_0010.HEIC"), 1512, 2016, "live", when="2025:01:07 12:00:00")
    f.video(os.path.join(v, "Family/IMG_0010.MOV"), 640, 480, 2)
    # The other wall, including a section whose NAME also exists on the visible one.
    f.photo(os.path.join(h, "Private/IMG_0005.jpg"), 1200, 900, "P1", when="2021:02:03 08:00:00")
    f.photo(os.path.join(h, "Family/IMG_0011.jpg"), 1200, 900, "HF", when="2022:02:03 08:00:00")
    point_at(DATA)
    # The shared library keeps its full-size files, so that the tests below can
    # read them. Removing them after conversion has tests of its own
    # (TestSmallCopiesOnly), in a library of its own.
    config.KEEP_ORIGINALS = True

    # Every conversion in this module happens here, with the library of
    # originals made read-only first. Any code path in the CONVERTER that tried
    # to write, rename or delete an original would fail.
    warnings.simplefilter("ignore", ResourceWarning)   # Flask's test client leaves files to the GC
    PROOF["before"] = tree_state(MEDIA)
    for folder, _, files in os.walk(MEDIA):
        for name in files:
            os.chmod(os.path.join(folder, name), stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        os.chmod(folder, stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)
    PROOF["writable_during_run"] = os.access(os.path.join(MEDIA, "Visible", "Family"), os.W_OK)
    PROOF["tally"] = convert_everything()
    PROOF["after"] = tree_state(MEDIA)
    for folder, _, _ in os.walk(MEDIA):
        os.chmod(folder, 0o755)
    auth.set_passwords(ADMIN, None)


def tearDownModule():
    library.close()
    for folder, dirs, _ in os.walk(ROOT):
        for d in dirs:
            os.chmod(os.path.join(folder, d), 0o755)
    shutil.rmtree(ROOT, ignore_errors=True)


class TestOriginalsUntouched(unittest.TestCase):
    """The converter reads originals and never alters them.

    setUpModule converted the whole library with the originals read-only at the
    filesystem level, and recorded every checksum before and after. These tests
    are the verdict on that run.
    """

    def test_the_run_really_was_read_only(self):
        self.assertFalse(PROOF["writable_during_run"], "the test did not lock the folder; it proves nothing")

    def test_everything_converted_without_needing_to_write_there(self):
        tally = PROOF["tally"]
        self.assertEqual(tally.get("error", 0), 0, library.failures())
        self.assertEqual(tally.get("ready"), 11)      # 9 photos + 2 videos
        self.assertEqual(tally.get("paired"), 1)      # the Live Photo's motion clip

    def test_every_original_is_byte_for_byte_identical(self):
        before, after = PROOF["before"], PROOF["after"]
        self.assertEqual(len(before), 12)
        self.assertEqual(sorted(before), sorted(after), "a file appeared or vanished among the originals")
        for name in before:
            self.assertEqual(before[name], after[name], f"{name} was modified (content, size or timestamp)")

    def test_the_web_server_never_opens_an_original(self):
        import inspect
        from waterfall import app as app_module
        source = inspect.getsource(app_module)
        self.assertNotIn("MEDIA_DIR", source, "only the small copies may be served")


class TestPipeline(unittest.TestCase):
    def test_heic_photo_gets_three_sizes_and_its_metadata(self):
        it = item_named("IMG_0001.HEIC")
        self.assertEqual((it["width"], it["height"]), (1512, 2016))
        self.assertEqual(it["taken_local"], "2024-06-01 10:00:00")
        self.assertEqual(it["taken_src"], "camera")
        self.assertEqual(it["meta"]["camera"], "Apple iPhone 15 Pro")
        self.assertAlmostEqual(it["meta"]["lat"], 59.91, places=2)
        folder = media.deriv_dir(it["key"])
        from PIL import Image
        sizes = {}
        for n in "tml":
            with Image.open(os.path.join(folder, f"{n}.webp")) as img:
                sizes[n] = img.size
        self.assertEqual(max(sizes["t"]), 400)
        self.assertEqual(max(sizes["m"]), 1680)
        self.assertEqual(sizes["l"], (1512, 2016))          # never enlarged
        self.assertLess(it["sizes"]["t"], it["sizes"]["m"])

    def test_sideways_photo_is_turned_upright(self):
        it = item_named("IMG_0007.jpg")
        self.assertEqual((it["width"], it["height"]), (1200, 1600))

    def test_plain_video_ladder_never_upscales(self):
        it = item_named("IMG_0008.mp4")
        self.assertEqual([r["name"] for r in it["rungs"]], ["360", "540", "720"])
        self.assertEqual((it["rungs"][-1]["w"], it["rungs"][-1]["h"]), (1280, 720))
        self.assertFalse(it["hdr"])
        self.assertAlmostEqual(it["duration"], 5.0, delta=0.3)

    def test_iphone_style_hdr_portrait_video(self):
        it = item_named("IMG_0009.MOV")
        self.assertTrue(it["hdr"], "HLG footage must be recognised, or it comes out grey")
        self.assertEqual((it["width"], it["height"]), (1080, 1920), "portrait must come out upright")
        self.assertEqual([r["name"] for r in it["rungs"]], ["360", "540", "720", "1080"])
        folder = os.path.join(media.deriv_dir(it["key"]), "v")
        info = media.video_frame_info(os.path.join(folder, "1080.m4s"))
        self.assertEqual((info["width"], info["height"]), (1080, 1920))
        self.assertEqual(info["trc"], "bt709", "the copies must be ordinary SDR video")
        with open(os.path.join(folder, "540.m3u8"), encoding="utf-8") as f:
            playlist = f.read()
        self.assertIn("#EXT-X-MAP:URI=\"540.m4s\"", playlist)
        self.assertIn("#EXT-X-BYTERANGE", playlist)
        self.assertIn("#EXT-X-ENDLIST", playlist)

    def test_video_has_a_small_silent_wall_preview(self):
        it = item_named("IMG_0008.mp4")
        preview = os.path.join(media.deriv_dir(it["key"]), "p.mp4")
        self.assertEqual(it["sizes"]["p"], os.path.getsize(preview))
        self.assertLess(it["sizes"]["p"], 600_000, "a preview must stay a fraction of a second of the link")
        info = media.video_frame_info(preview)
        self.assertFalse(info["has_audio"])
        self.assertEqual((info["width"], info["height"]), (640, 360))

    def test_a_large_original_gets_a_1440p_size(self):
        # The top rung: the first size that fills an iPhone's screen.
        src = fixtures.video(os.path.join(ROOT, "big", "IMG_0100.mp4"), 2560, 1440, 1)
        result = media.make_video(src, os.path.join(ROOT, "big-out"), fps=30)
        self.assertEqual([r["name"] for r in result["rungs"]], ["360", "540", "720", "1080", "1440"])
        top = result["rungs"][-1]
        self.assertEqual((top["w"], top["h"], top["codecs"].split(",")[0]), (2560, 1440, "avc1.640032"))
        made = media.video_frame_info(os.path.join(ROOT, "big-out", "v", "1440.m4s"))
        self.assertEqual((made["width"], made["height"]), (2560, 1440))

    def test_rungs_report_measured_bitrates(self):
        for r in item_named("IMG_0009.MOV")["rungs"]:
            self.assertGreater(r["avg"], 0)
            self.assertGreaterEqual(r["peak"], r["avg"] * 0.9)

    def test_the_feed_says_how_large_each_size_of_a_video_is(self):
        # The auto-scroll fetches the next video whole at the largest size that
        # arrives in time, so the page is told each size's bytes, in the order
        # of the names, and they are the files it would fetch.
        it = item_named("IMG_0009.MOV")
        entry = next(e for e in library.feed("visible", None, "new", 1, 0, 100, "video") if e["id"] == it["id"])
        self.assertEqual(entry["r"], ["360", "540", "720", "1080"])
        folder = os.path.join(media.deriv_dir(it["key"]), "v")
        self.assertEqual(entry["rb"], [os.path.getsize(os.path.join(folder, f"{r}.m4s")) for r in entry["r"]])
        self.assertEqual(entry["rb"], sorted(entry["rb"]), "smallest first, as the names are")
        photo = next(e for e in library.feed("visible", None, "new", 1, 0, 100, "photo"))
        self.assertNotIn("rb", photo)

    def test_live_photo_motion_clip_is_not_an_item(self):
        row = library.connect().execute("SELECT status FROM items WHERE name='IMG_0010.MOV'").fetchone()
        self.assertEqual(row["status"], "paired")
        names = [library.item(i, True)["name"] for i in ids("visible")]
        self.assertIn("IMG_0010.HEIC", names)
        self.assertNotIn("IMG_0010.MOV", names)

    def test_a_live_photo_keeps_its_clip_as_one_small_moving_copy(self):
        still = item_named("IMG_0010.HEIC")
        self.assertEqual(still["kind"], "photo")
        self.assertEqual((still["live"]["w"], still["live"]["h"]), (640, 480))
        self.assertTrue(still["live"]["has_audio"])
        self.assertAlmostEqual(still["live"]["duration"], 2.0, delta=0.3)
        clip = os.path.join(media.deriv_dir(still["key"]), "live.mp4")
        self.assertEqual(os.path.getsize(clip), still["sizes"]["live"])
        made = media.video_frame_info(clip)
        self.assertEqual((made["width"], made["height"], made["has_audio"]), (640, 480, True))
        # The feed marks it, and marks nothing else.
        marked = {i["id"] for i in library.feed("visible", None, "new", 1, 0, 100) if i.get("lv")}
        self.assertEqual(marked, {still["id"]})
        self.assertNotIn("live", item_named("IMG_0004.HEIC"))
        self.assertEqual(library.counts()["live"], 1)
        # A clip is never enlarged, and one bigger than the top size is brought down to it.
        big = fixtures.video(os.path.join(ROOT, "scratch-live", "big.mov"), 1440, 1920, 1, fps=60, hdr=True)
        out = media.make_live(big, os.path.join(ROOT, "scratch-live", "live.mp4"), fps=60)
        self.assertEqual((out["w"], out["h"]), (1080, 1440))
        self.assertNotIn(media.video_frame_info(os.path.join(ROOT, "scratch-live", "live.mp4"))["trc"],
                         media.HDR_TRANSFERS, "an HDR clip comes out in ordinary colour, like every other copy")
        self.assertFalse(os.path.exists(os.path.join(ROOT, "scratch-live", "live.mp4.part")))

    def test_index_can_be_rebuilt_without_converting_again(self):
        # Throw the database away; the small copies describe themselves.
        scratch = os.path.join(ROOT, "rebuilt")
        os.makedirs(scratch)
        os.symlink(os.path.join(DATA, "d"), os.path.join(scratch, "d"))
        library.close()
        auth.forget_cached()
        config.DATA_DIR, config.DB_PATH = scratch, os.path.join(scratch, "waterfall.db")
        calls = []
        real_photo, real_video = media.make_photo, media.make_video
        media.make_photo = lambda *a, **k: calls.append("photo") or real_photo(*a, **k)
        media.make_video = lambda *a, **k: calls.append("video") or real_video(*a, **k)
        try:
            tally = convert_everything()
        finally:
            media.make_photo, media.make_video = real_photo, real_video
            point_at(DATA)
        self.assertEqual(tally.get("ready"), 11)
        self.assertEqual(calls, [], "nothing should have been converted a second time")


class TestFilesFromStrangers(unittest.TestCase):
    """The owner imports files they were sent. A file must not be able to send
    the converter anywhere."""

    def test_a_playlist_dressed_as_a_video_fetches_nothing(self):
        # A "video" that is really a list of addresses to open. ffmpeg will
        # follow one if it is allowed to; here it is held to the file itself.
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        listener.settimeout(0.2)
        port, calls, done = listener.getsockname()[1], [], threading.Event()

        def listen():
            while not done.is_set():
                try:
                    conn, _ = listener.accept()
                except OSError:
                    continue
                calls.append(1)
                conn.close()

        thread = threading.Thread(target=listen, daemon=True)
        thread.start()
        folder = tempfile.mkdtemp(prefix="waterfall-stranger-")
        try:
            for name in ("clip.mov", "clip.mp4", "clip.m3u8"):
                path = os.path.join(folder, name)
                with open(path, "w", encoding="utf-8") as f:
                    f.write("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
                            f"#EXTINF:2.0,\nhttp://127.0.0.1:{port}/segment.ts\n#EXT-X-ENDLIST\n")
                with self.assertRaises(media.MediaError):
                    media.video_frame_info(path)
                with self.assertRaises(media.MediaError):
                    media.make_video(path, os.path.join(folder, "out-" + name))
        finally:
            done.set()
            thread.join()
            listener.close()
            shutil.rmtree(folder, ignore_errors=True)
        self.assertEqual(calls, [], "the converter went to the network because a file told it to")

    def test_every_command_that_opens_an_imported_file_is_held_to_that_file(self):
        info = {"width": 1280, "height": 720, "trc": "bt709", "pix": "yuv420p", "rotation": 0, "has_audio": False}
        planned = media.plan_ladder(1280, 720)
        for choice in (media.SOFTWARE, {"stage": "gpu-scale", "api": "vaapi", "driver": "iHD"},
                       {"stage": "decode", "api": "vaapi", "driver": None}):
            cmd = media._ladder_command("/in/clip.mov", "/out", info, 30, planned, choice)
            at = cmd.index("/in/clip.mov")
            self.assertEqual(cmd[at - 1], "-i")
            self.assertEqual(cmd[at - 3:at - 1], ["-protocol_whitelist", "file,crypto,data"], choice)


class TestRecipeUpgrade(unittest.TestCase):
    """A recipe change must not cost a second conversion when it need not."""

    def test_old_copies_gain_a_preview_without_reconverting(self):
        row = library.connect().execute("SELECT * FROM items WHERE name='IMG_0008.mp4'").fetchone()
        folder = media.deriv_dir(row["key"])
        done_file = os.path.join(folder, "done.json")
        with open(done_file, encoding="utf-8") as f:
            old = json.load(f)
        old["pipeline"] = 1                      # pretend the old recipe made these
        old["sizes"].pop("p")
        os.remove(os.path.join(folder, "p.mp4"))
        with open(done_file, "w", encoding="utf-8") as f:
            json.dump(old, f)
        calls = []
        real = media.make_video
        media.make_video = lambda *a, **k: calls.append(1) or real(*a, **k)
        try:
            self.assertEqual(library.convert(row), "ready")
        finally:
            media.make_video = real
        self.assertEqual(calls, [], "the ladder must not be made again")
        self.assertTrue(os.path.exists(os.path.join(folder, "p.mp4")))
        with open(done_file, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["pipeline"], PIPELINE)

    def test_a_larger_size_is_made_only_while_the_full_size_file_is_still_here(self):
        # Copies made before 1440p existed, from a 4K portrait clip.
        key = "ab" + "0" * 22
        folder = media.deriv_dir(key)
        os.makedirs(os.path.join(folder, "v"))
        rungs = [{"name": n, "w": 1, "h": 1, "bytes": 1, "peak": 1, "avg": 1, "codecs": "x"} for n in ("360", "1080")]
        for name in ("t.webp", "m.webp", "p.mp4", "v/360.m4s", "v/360.m3u8", "v/1080.m4s", "v/1080.m3u8"):
            with open(os.path.join(folder, name), "wb") as f:
                f.write(b"x")
        old = {"pipeline": 2, "kind": "video", "width": 2160, "height": 3840, "duration": 5.0,
               "rungs": rungs, "sizes": {"t": 1, "m": 1, "p": 1}}

        def reset(**changes):
            with open(os.path.join(folder, "done.json"), "w", encoding="utf-8") as f:
                json.dump({**old, **changes}, f)

        reset()
        self.assertIsNone(library._upgrade_done(key, "video", have_original=True),
                          "the file is here and could have a 1440p size: make the ladder again")
        reset()
        kept = library._upgrade_done(key, "video", have_original=False)
        self.assertEqual((kept["pipeline"], [r["name"] for r in kept["rungs"]]), (PIPELINE, ["360", "1080"]),
                         "the file has gone: keep what exists, topping out at 1080p")
        reset(width=1080, height=1920)
        self.assertEqual(library._upgrade_done(key, "video", have_original=True)["pipeline"], PIPELINE,
                         "a 1080p original could never have a 1440p size: nothing to redo")
        os.remove(os.path.join(folder, "v", "1080.m4s"))
        reset()
        self.assertIsNone(library._upgrade_done(key, "video", have_original=False),
                          "an old record is kept only if every copy it names is really there")
        shutil.rmtree(folder)


class TestPlans(unittest.TestCase):
    def test_short_clip_preview_uses_its_opening(self):
        self.assertEqual(media.preview_segments(3.0), [(0.0, 3.0)])
        self.assertEqual(media.preview_segments(8.0), [(0.0, 6.0)])

    def test_long_clip_preview_is_sampled_across_its_length(self):
        pieces = media.preview_segments(900.0)          # fifteen minutes
        self.assertEqual([start for start, _ in pieces], [90.0, 315.0, 540.0, 765.0])
        self.assertEqual(sum(length for _, length in pieces), 6.0)
        for start, length in media.preview_segments(8.1):
            self.assertLessEqual(start + length, 8.1)

    def test_ladder_sizes(self):
        self.assertEqual([(r.name, w, h) for r, w, h in media.plan_ladder(3840, 2160)],
                         [("360", 640, 360), ("540", 960, 540), ("720", 1280, 720), ("1080", 1920, 1080),
                          ("1440", 2560, 1440)])
        self.assertEqual([(w, h) for _, w, h in media.plan_ladder(2160, 3840)],
                         [(360, 640), (540, 960), (720, 1280), (1080, 1920), (1440, 2560)])
        self.assertEqual([r.name for r, _, _ in media.plan_ladder(1920, 1080)], ["360", "540", "720", "1080"],
                         "a 1080p original gets no made-up 1440p")
        self.assertEqual([(w, h) for _, w, h in media.plan_ladder(480, 270)], [(480, 270)])
        for _, w, h in media.plan_ladder(1437, 1079):
            self.assertEqual((w % 2, h % 2), (0, 0), "H.264 needs even dimensions")

    def test_dates_keep_their_timezone_for_display_and_lose_it_for_sorting(self):
        local, ts = media._parse_date("2025:07:04 17:30:00+02:00")
        self.assertEqual((local, ts), ("2025-07-04 17:30:00", 1751643000.0))     # 15:30 UTC
        self.assertEqual(media._parse_date("2025:07:04 17:30:00.123Z")[0], "2025-07-04 17:30:00")
        for junk in ("0000:00:00 00:00:00", "not a date", None):
            self.assertIsNone(media._parse_date(junk))


class TestHardwarePath(unittest.TestCase):
    """The video chip is used only if a real test conversion proves it works,
    and a file it trips on is redone in software."""

    def test_filters_for_a_portrait_clip_resized_on_the_chip(self):
        info = {"width": 2160, "height": 3840, "pix": "yuv420p10le", "rotation": 90, "trc": "arib-std-b67"}
        chip = {"stage": "gpu-scale", "api": "vaapi", "driver": "iHD"}
        head = media._head(chip, info, 59.94, 1080, 1920)
        # Halve the frame rate, resize on the chip as STORED (sideways), bring it
        # back as 10-bit, then turn it upright.
        self.assertEqual(head, ["fps=30", "scale_vaapi=w=1920:h=1080:format=p010", "hwdownload",
                                "format=p010le", "transpose=1"])
        args = media._hw_input(chip)
        self.assertEqual(args[:4], ["-hwaccel", "vaapi", "-hwaccel_device", config.VAAPI_DEVICE])
        self.assertIn("-noautorotate", args)
        self.assertEqual(args[-2:], ["-display_rotation:v:0", "0"], "or the result is turned twice")
        self.assertEqual(media._hw_env(chip)["LIBVA_DRIVER_NAME"], "iHD")
        self.assertEqual(media._head(dict(chip, stage="decode"), info, 30, 1080, 1920), ["scale=1080:1920:flags=bicubic"])
        self.assertEqual(media._hw_input(media.SOFTWARE), [])

    def test_a_chip_that_fails_falls_back_to_software_for_that_file(self):
        src = os.path.join(MEDIA, "Visible", "Family", "IMG_0008.mp4")
        out = os.path.join(ROOT, "fallback")
        saved = dict(media.hardware)
        # A device that does not exist: the chip attempt must fail, the file must not.
        media.hardware.update(use={"stage": "decode", "api": "vaapi", "driver": None}, fallbacks=0)
        try:
            result = media.make_video(src, out, fps=30)
            self.assertEqual(media.hardware["fallbacks"], 1)
        finally:
            media.hardware.clear()
            media.hardware.update(saved)
        self.assertEqual(result["made_by"], "software")
        self.assertEqual([r["name"] for r in result["rungs"]], ["360", "540", "720"])

    def test_the_self_test_rejects_a_wrong_picture(self):
        a = bytes([10] * 2304)
        self.assertTrue(media._same_picture(a, bytes([14] * 2304)))
        self.assertFalse(media._same_picture(a, bytes([200] * 2304)))
        self.assertFalse(media._same_picture(a, None))

    def test_no_chip_means_software_and_says_why(self):
        saved_mode, saved_dev = config.HWACCEL, config.VAAPI_DEVICE
        try:
            config.HWACCEL = "off"
            self.assertEqual(media._candidates()[0], [])
            self.assertIn("switched off", media._candidates()[1])
        finally:
            config.HWACCEL, config.VAAPI_DEVICE = saved_mode, saved_dev


class TestPlaces(unittest.TestCase):
    """City and country from a position, with no internet connection."""

    def test_names_the_city_a_person_would(self):
        self.assertEqual(places.nearest(48.8584, 2.2945), "Paris, France")          # not "Paris 16 Passy"
        self.assertEqual(places.nearest(35.6812, 139.7671), "Tokyo, Japan")         # not the ward of Chuo
        self.assertEqual(places.nearest(59.91, 10.75), "Oslo, Norway")
        self.assertEqual(places.nearest(48.8049, 2.1204), "Versailles, France")     # a town keeps its name

    def test_a_hand_made_name_wins_inside_its_circle_and_only_there(self):
        places._load()
        saved = list(places._preferred)
        # A park beside a town, and one building inside the park.
        places._preferred[:] = [(48.8070, 2.1100, "Palace Gardens", "FR", 2.5),
                                (48.8146, 2.1048, "Grand Trianon", "FR", 0.4)]
        try:
            self.assertEqual(places.nearest(48.8146, 2.1050), "Grand Trianon, France")
            self.assertEqual(places.nearest(48.8000, 2.1000), "Palace Gardens, France")
            self.assertEqual(places.nearest(48.8584, 2.2945), "Paris, France")
            self.assertEqual(places.nearest(35.6812, 139.7671), "Tokyo, Japan")
        finally:
            places._preferred[:] = saved

    def test_your_own_names_are_read_from_the_data_folder(self):
        folder = tempfile.mkdtemp(prefix="waterfall-places-")
        mine = os.path.join(folder, "places-preferred.tsv")
        with open(mine, "w", encoding="utf-8") as f:
            f.write("# my places\nGrand Trianon\tFR\t48.8146\t2.1048\t0.4\ta note\n"
                    "this line is damaged\nOrangery\tFR\t48.8020\t2.1180\t0.2\n")
        saved, config.PLACES_FILE, places._grid = config.PLACES_FILE, mine, None
        try:
            self.assertEqual(places.nearest(48.8146, 2.1050), "Grand Trianon, France")
            self.assertEqual(places.nearest(48.8020, 2.1180), "Orangery, France",
                             "a damaged line must lose only itself")
        finally:
            config.PLACES_FILE, places._grid = saved, None
            shutil.rmtree(folder, ignore_errors=True)
        self.assertNotIn("Trianon", places.nearest(48.8146, 2.1050))

    def test_every_line_of_the_list_that_ships_is_read(self):
        path = os.path.join(os.path.dirname(places.__file__), "data", "places-preferred.tsv")
        with open(path, encoding="utf-8") as f:
            rows = [line for line in f if line.strip() and not line.startswith("#")]
        places._load()
        self.assertEqual(len(places._preferred), len(rows))

    def test_the_list_of_towns_says_where_it_came_from(self):
        # GeoNames is CC BY 4.0: the credit has to travel with the data.
        path = os.path.join(os.path.dirname(places.__file__), "data", "ATTRIBUTION.txt")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        for needed in ("GeoNames", "geonames.org", "creativecommons.org/licenses/by/4.0"):
            self.assertIn(needed, text)

    def test_says_nothing_rather_than_guess(self):
        self.assertIsNone(places.nearest(30.0, -40.0))      # mid-Atlantic
        self.assertIsNone(places.nearest(None, None))
        self.assertIsNone(places.nearest(999, 999))

    def test_details_carry_the_place(self):
        from waterfall.app import app
        c = app.test_client()
        d = c.get(f"/api/item/{item_named('IMG_0001.HEIC')['id']}").get_json()
        self.assertEqual(d["place"], "Oslo, Norway")


class TestWalls(unittest.TestCase):
    """Two roots, never mixed; a folder's root decides who sees it."""

    def test_each_wall_lists_only_its_own_sections(self):
        visible, hidden = section_ids("visible"), section_ids("hidden")
        self.assertEqual(set(visible), {"", "Family", "Travel", "Travel/Japan", "Travel/Norway"})
        self.assertEqual(set(hidden), {"Family", "Private"})
        self.assertNotEqual(visible["Family"], hidden["Family"], "same name, different sections")
        by_path = {s["path"]: s for s in library.sections("visible")}
        self.assertEqual(by_path[""]["name"], "Unsorted")
        self.assertEqual((by_path["Travel"]["photos"], by_path["Travel"]["total_photos"]), (0, 3))
        self.assertEqual(by_path["Travel"]["total_videos"], 1)
        self.assertEqual((by_path["Travel"]["depth"], by_path["Travel/Norway"]["depth"]), (0, 1))

    def test_feeds_never_mix(self):
        self.assertEqual(len(ids("visible")), 9)
        self.assertEqual(len(ids("hidden")), 2)
        self.assertFalse(set(ids("visible")) & set(ids("hidden")))
        self.assertEqual(library.totals("visible"), {"photos": 7, "videos": 2})
        self.assertEqual(library.totals("hidden"), {"photos": 2, "videos": 0})

    def test_a_section_from_one_wall_cannot_be_read_through_the_other(self):
        hidden = section_ids("hidden")
        self.assertEqual(ids("visible", section=hidden["Private"]), [])
        self.assertEqual(len(ids("hidden", section=hidden["Private"])), 1)

    def test_a_section_feed_includes_everything_beneath_it(self):
        sec = section_ids("visible")
        self.assertEqual(len(ids("visible", section=sec["Travel"])), 4)
        self.assertEqual(len(ids("visible", section=sec["Travel/Norway"])), 2)
        self.assertEqual(len(ids("visible", section=sec[""])), 1)      # "Unsorted": the loose file only

    def test_hidden_items_and_their_files_need_permission(self):
        secret = item_named("IMG_0005.jpg")
        self.assertEqual(secret["realm"], "hidden")
        self.assertIsNone(library.item(secret["id"], allow_hidden=False))
        self.assertIsNone(library.find_ready_by_key(secret["key"], allow_hidden=False))
        self.assertIsNotNone(library.find_ready_by_key(secret["key"], allow_hidden=True))
        public = item_named("IMG_0004.HEIC", hidden_ok=False)
        self.assertEqual(public["realm"], "visible")
        self.assertIsNotNone(library.find_ready_by_key(public["key"], allow_hidden=False))

    def test_shuffle_is_stable_complete_and_seeded(self):
        def walk(seed):
            got, offset = [], 0
            while True:
                page = library.feed("visible", None, "shuffle", seed, offset, 4)
                got += [i["id"] for i in page]
                offset += 4
                if len(page) < 4:
                    return got
        first = walk(42)
        self.assertEqual(len(first), 9)
        self.assertEqual(len(set(first)), 9, "paging repeated or skipped an item")
        self.assertEqual(first, walk(42), "the same seed must give the same order")
        self.assertNotEqual(first, walk(43), "a new seed must reshuffle")

    def test_orders_and_kinds(self):
        con = library.connect()
        when = lambda i: con.execute("SELECT taken_ts FROM items WHERE id=?", (i,)).fetchone()[0]
        new = [when(i) for i in ids("visible", order="new")]
        self.assertEqual(new, sorted(new, reverse=True))
        old = [when(i) for i in ids("visible", order="old")]
        self.assertEqual(old, sorted(old))
        self.assertEqual(len(ids("visible", kind="video")), 2)
        self.assertEqual(len(ids("visible", kind="photo")), 7)


class TestTags(unittest.TestCase):
    """One home folder; tags add an item to other categories without a copy."""

    def setUp(self):
        con = library.connect()
        with con:
            con.execute("DELETE FROM tags")
        for folder, _, files in os.walk(config.DERIV_DIR):
            if "tags.json" in files:
                os.remove(os.path.join(folder, "tags.json"))

    tearDown = setUp

    def test_a_tag_named_after_a_section_shows_the_item_there_too(self):
        norway = item_named("IMG_0001.HEIC")
        family = section_ids("visible")["Family"]
        before = ids("visible", section=family)
        self.assertNotIn(norway["id"], before)
        self.assertEqual(library.set_tag(norway["id"], "#family", True), ["family"])
        self.assertEqual(set(ids("visible", section=family)), set(before) | {norway["id"]})
        counted = {s["path"]: s for s in library.sections("visible")}["Family"]
        self.assertEqual(counted["total_photos"] + counted["total_videos"], len(before) + 1)
        # It still lives where it lived, and there is still one file.
        self.assertEqual(item_named("IMG_0001.HEIC")["section_path"], "Travel/Norway")
        self.assertEqual([t["tag"] for t in library.tag_list("visible")], [],
                         "a tag that matches a section is shown inside it, not listed again")

    def test_a_new_word_becomes_a_category_of_its_own(self):
        a, b = item_named("IMG_0001.HEIC"), item_named("IMG_0008.mp4")
        library.set_tag(a["id"], "Best of", True)
        library.set_tag(b["id"], "best of", True)            # same tag, typed differently
        listed = library.tag_list("visible")
        self.assertEqual([(t["tag"].lower(), t["photos"], t["videos"]) for t in listed], [("best of", 1, 1)])
        self.assertEqual(set(ids("visible", tag="BEST OF")), {a["id"], b["id"]})
        library.set_tag(a["id"], "Best of", False)
        self.assertEqual(ids("visible", tag="Best of"), [b["id"]])

    def test_tags_never_cross_between_the_walls(self):
        secret = item_named("IMG_0005.jpg")
        library.set_tag(secret["id"], "Family", True)        # a section name on BOTH walls
        library.set_tag(secret["id"], "Holiday", True)
        visible_family = section_ids("visible")["Family"]
        self.assertNotIn(secret["id"], ids("visible", section=visible_family))
        self.assertEqual(ids("visible", tag="Holiday"), [])
        self.assertEqual([t["tag"] for t in library.tag_list("visible")], [],
                         "the name of a tag used only on hidden items must not show on the visible wall")
        self.assertNotIn("Holiday", library.tag_suggestions("visible"))
        self.assertIn(secret["id"], ids("hidden", section=section_ids("hidden")["Family"]))
        self.assertEqual(ids("hidden", tag="Holiday"), [secret["id"]])

    def test_tags_survive_the_index_being_thrown_away(self):
        it = item_named("IMG_0003.HEIC")
        library.set_tag(it["id"], "Keep me", True)
        con = library.connect()
        with con:
            con.execute("DELETE FROM tags")
            con.execute("UPDATE items SET status='new' WHERE id=?", (it["id"],))
        convert_everything()
        self.assertEqual(item_named("IMG_0003.HEIC")["tags"], ["Keep me"])

    def test_bad_tags_are_refused(self):
        it = item_named("IMG_0001.HEIC")
        for bad in ("", "   ", "#", "a/b", "x" * 41):
            with self.assertRaises(ValueError):
                library.set_tag(it["id"], bad, True)
        self.assertIsNone(library.set_tag(999999, "ok", True))
        self.assertEqual(library.clean_tag("  #Two   words "), "Two words")


class TestAuth(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="waterfall-auth-")
        point_at(self.dir, os.path.join(self.dir, "media"))
        auth._FAILS.clear()

    def tearDown(self):
        point_at(DATA)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_admin_password_and_optional_viewing_password(self):
        self.assertFalse(auth.is_configured())
        auth.set_passwords(ADMIN, None)
        self.assertTrue(auth.is_configured())
        self.assertFalse(auth.has_viewer())
        self.assertEqual(auth.check(ADMIN, "a"), "admin")
        self.assertIsNone(auth.check("something else", "a"))
        auth.set_passwords(None, VIEWER)
        self.assertTrue(auth.has_viewer())
        self.assertEqual(auth.check(VIEWER, "a"), "viewer")
        self.assertNotIn(ADMIN, json.dumps(library.get_setting("admin_hash")))
        auth.set_passwords(None, None, clear_viewer=True)
        self.assertFalse(auth.has_viewer())

    def test_passwords_must_differ_and_be_long_enough(self):
        with self.assertRaises(ValueError):
            auth.set_passwords("same-password", "same-password")
        with self.assertRaises(ValueError):
            auth.set_passwords("short", None)
        auth.set_passwords(ADMIN, VIEWER)
        with self.assertRaises(ValueError):
            auth.set_passwords(None, ADMIN)          # viewer := current admin password
        with self.assertRaises(ValueError):
            auth.set_passwords(VIEWER, None)         # admin := current viewer password

    def test_changing_a_password_signs_everyone_out(self):
        auth.set_passwords(ADMIN, VIEWER)
        token = auth.issue("admin")
        self.assertEqual(auth.role_of(token), "admin")
        auth.set_passwords("another-admin", None)
        self.assertIsNone(auth.role_of(token))
        self.assertIsNone(auth.role_of("forged.token.value"))
        self.assertIsNone(auth.role_of(None))

    def test_the_admin_sign_in_lapses_when_left_alone_and_a_viewers_does_not(self):
        auth.set_passwords(ADMIN, VIEWER)
        admin, viewer = auth.issue("admin"), auth.issue("viewer")
        self.assertEqual(auth.role_of(admin), "admin")
        self.assertAlmostEqual(auth.admin_seconds_left(admin), config.ADMIN_IDLE, delta=2)
        self.assertEqual(config.ADMIN_IDLE, 30 * 60)
        real = time.time
        try:
            time.time = lambda: real() + config.ADMIN_IDLE - 5
            self.assertEqual(auth.role_of(admin), "admin")
            time.time = lambda: real() + config.ADMIN_IDLE + 5
            self.assertEqual(auth.role_of(admin), "viewer", "left alone too long, the admin is a viewer again")
            self.assertEqual(auth.admin_seconds_left(admin), 0)
            self.assertEqual(auth.role_of(viewer), "viewer")
            time.time = lambda: real() + 30 * 86400
            self.assertEqual(auth.role_of(viewer), "viewer", "a viewer is not asked again for sixty days")
        finally:
            time.time = real

    def test_an_upload_ticket_adds_files_and_proves_nothing_else(self):
        auth.set_passwords(ADMIN, None)
        ticket = auth.issue_ticket()
        self.assertTrue(auth.ticket_ok(ticket))
        self.assertIsNone(auth.role_of(ticket), "a ticket is not a sign-in")
        self.assertFalse(auth.ticket_ok(auth.issue("admin")), "and a sign-in is not a ticket")
        self.assertFalse(auth.ticket_ok("forged.ticket.value"))
        self.assertFalse(auth.ticket_ok(None))
        real = time.time
        try:
            time.time = lambda: real() + auth.TICKET_AGE + 5
            self.assertFalse(auth.ticket_ok(ticket), "a day is the longest an upload is given")
        finally:
            time.time = real
        auth.set_passwords("another-admin", None)
        self.assertFalse(auth.ticket_ok(ticket), "a change of password cancels it")

    def test_guessing_is_throttled_at_sign_in_and_at_the_import_door(self):
        auth.set_passwords(ADMIN, None)
        for _ in range(auth.FAIL_LIMIT):
            self.assertIsNone(auth.check("wrong", "10.0.0.9"))
        self.assertGreater(auth.throttled("10.0.0.9"), 0)
        self.assertFalse(auth.check_admin(ADMIN, "10.0.0.9"), "even the right password must wait")
        self.assertEqual(auth.throttled("10.0.0.10"), 0)
        self.assertTrue(auth.check_admin(ADMIN, "10.0.0.10"))

    def test_signing_in_as_a_viewer_does_not_buy_more_guesses(self):
        # A viewer is exactly who might try to guess the admin password.
        auth.set_passwords(ADMIN, VIEWER)
        for _ in range(auth.FAIL_LIMIT - 1):
            self.assertIsNone(auth.check("wrong", "10.0.0.30"))
        self.assertEqual(auth.check(VIEWER, "10.0.0.30"), "viewer")
        self.assertIsNone(auth.check("wrong", "10.0.0.30"))
        self.assertGreater(auth.throttled("10.0.0.30"), 0)
        self.assertIsNone(auth.check(ADMIN, "10.0.0.30"), "even the right password must wait")
        # The admin's own right password does wipe the slate, as it should.
        for _ in range(auth.FAIL_LIMIT - 1):
            auth.check("wrong", "10.0.0.31")
        self.assertEqual(auth.check(ADMIN, "10.0.0.31"), "admin")
        self.assertNotIn("10.0.0.31", auth._FAILS)

    def test_a_burst_of_guesses_is_counted_before_it_is_checked(self):
        # Thirty guesses sent at the same moment. If each were only counted once
        # checked, all thirty would be checked before the first was counted.
        auth.set_passwords(ADMIN, None)
        checked, real = [], auth._matches

        def slow(password, stored):
            checked.append(1)
            time.sleep(0.05)
            return real(password, stored)

        def guess():
            try:
                auth.check_admin("wrong", "10.0.0.40")
            finally:
                library.close()

        auth._matches = slow
        try:
            threads = [threading.Thread(target=guess) for _ in range(30)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            auth._matches = real
        self.assertEqual(len(checked), auth.FAIL_LIMIT)

    def test_the_list_of_addresses_cannot_grow_without_end(self):
        auth.set_passwords(ADMIN, None)
        saved, auth.FAILS_KEPT = auth.FAILS_KEPT, 50
        try:
            long_ago = time.time() - auth.FAIL_WINDOW - 1
            auth._FAILS.update({f"old-{i}": [long_ago] for i in range(50)})
            self.assertTrue(auth.check_admin(ADMIN, "new-address"), "expired guesses must be swept, not counted")
            self.assertEqual(len(auth._FAILS), 0)
            auth._FAILS.update({f"live-{i}": [time.time()] for i in range(50)})
            self.assertFalse(auth.check_admin("a-guess", "one-more-address"), "full of live guessers: wait")
            self.assertEqual(len(auth._FAILS), 50)
            # The owner is not shut out by them: a password already proven needs
            # no place in the list. One not yet proven waits like any other.
            self.assertTrue(auth.check_admin(ADMIN, "one-more-address"))
            auth._PROVEN.clear()
            self.assertFalse(auth.check_admin(ADMIN, "one-more-address"), "not proven yet, and no room: wait")
            self.assertEqual(len(auth._FAILS), 50)
        finally:
            auth.FAILS_KEPT = saved

    def test_the_owner_copying_many_files_at_once_is_not_taken_for_a_guesser(self):
        # A file manager copying a folder sends many requests together, each
        # with the right password. Each used to be counted as a guess while it
        # was being checked, so the seventh was refused and the copy failed
        # with a permission error.
        auth.set_passwords(ADMIN, None)
        together, results = threading.Barrier(16), []

        def ask():
            try:
                together.wait()
                results.append(auth.check_admin(ADMIN, "10.0.0.50"))
            finally:
                library.close()

        threads = [threading.Thread(target=ask) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, [True] * 16)
        self.assertNotIn("10.0.0.50", auth._FAILS)

    def test_a_remembered_password_buys_no_guesses_and_does_not_outlive_a_change(self):
        auth.set_passwords(ADMIN, None)
        self.assertTrue(auth.check_admin(ADMIN, "10.0.0.60"))
        checked, real = [], auth._matches

        def counting(password, stored):
            checked.append(1)
            return real(password, stored)

        auth._matches = counting
        try:
            self.assertTrue(auth.check_admin(ADMIN, "10.0.0.60"))
            self.assertEqual(checked, [], "proved once, it is not checked the slow way again")
            # Wrong guesses are counted as before, and lock the address as before.
            for _ in range(auth.FAIL_LIMIT):
                self.assertFalse(auth.check_admin("wrong", "10.0.0.61"))
            self.assertEqual(len(checked), auth.FAIL_LIMIT)
            self.assertFalse(auth.check_admin(ADMIN, "10.0.0.61"), "even the right password must wait")
            self.assertFalse(auth.check_admin("wrong", "10.0.0.61"))
            self.assertEqual(len(checked), auth.FAIL_LIMIT, "and nothing is checked while it waits")
        finally:
            auth._matches = real
        auth.set_passwords("another-admin", None)
        self.assertFalse(auth.check_admin(ADMIN, "10.0.0.62"), "the old password goes with the change")
        self.assertTrue(auth.check_admin("another-admin", "10.0.0.62"))


class TestHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        point_at(DATA)
        from waterfall.app import app
        cls.app = app

    def setUp(self):
        auth._FAILS.clear()
        auth.set_passwords(None, None, clear_viewer=True)      # the normal arrangement: open viewing

    def client(self, password: str | None = None):
        c = self.app.test_client()
        if password:
            r = c.post("/api/login", json={"password": password}, headers={"X-Waterfall": "1"})
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return c

    def test_the_icon_is_there_for_tabs_and_home_screens_and_asks_for_no_password(self):
        # Asked for: the icon in a browser's tabs and new-tab page, and on an
        # iPhone's or iPad's Home Screen when the site is added there. Phones and
        # browsers fetch these without the page's cookies, so they answer even
        # behind a viewing password.
        from PIL import Image
        auth.set_passwords(None, "a viewing password")
        try:
            c = self.client()
            self.assertEqual(c.get("/api/sections").status_code, 401, "the wall itself stays shut")
            r = c.get("/favicon.ico")
            self.assertEqual((r.status_code, r.mimetype), (200, "image/vnd.microsoft.icon"))
            with Image.open(io.BytesIO(r.get_data())) as ico:
                self.assertEqual(sorted(ico.info["sizes"]), [(16, 16), (32, 32), (48, 48)])
            touch = c.get("/apple-touch-icon.png")
            self.assertEqual(touch.get_data(), c.get("/apple-touch-icon-precomposed.png").get_data())
            with Image.open(io.BytesIO(touch.get_data())) as png:
                # A Home Screen icon fills its square: a phone paints anything
                # see-through black, and cuts its own corners.
                self.assertEqual((png.format, png.size, png.mode), ("PNG", (180, 180), "RGB"))
            self.assertIn("public", touch.headers["Cache-Control"])
            m = c.get("/manifest.webmanifest")
            self.assertEqual((m.status_code, m.mimetype), (200, "application/manifest+json"))
            found = json.loads(m.get_data())
            self.assertEqual((found["name"], found["start_url"], found["display"]), ("Waterfall", "/", "standalone"))
            for entry in found["icons"]:
                got = c.get(entry["src"])
                self.assertEqual(got.status_code, 200, entry["src"])
                if entry["type"] == "image/png":
                    with Image.open(io.BytesIO(got.get_data())) as png:
                        self.assertEqual("%dx%d" % png.size, entry["sizes"])
                else:
                    drawing = ET.fromstring(got.get_data())
                    self.assertTrue(drawing.tag.endswith("svg"))
                    self.assertNotIn(b"<script", got.get_data())
            page = c.get("/").get_data(as_text=True)
            for line in ('<link rel="icon" href="/favicon.ico"', '<link rel="icon" href="/static/icon.svg',
                         '<link rel="apple-touch-icon" href="/static/apple-touch-icon.png',
                         '<link rel="manifest" href="/manifest.webmanifest">',
                         '<meta name="apple-mobile-web-app-title" content="Waterfall">'):
                self.assertIn(line, page)
        finally:
            auth.set_passwords(None, None, clear_viewer=True)

    def test_opening_the_address_shows_the_visible_wall_without_signing_in(self):
        c = self.client()
        me = c.get("/api/me").get_json()
        self.assertEqual((me["role"], me["admin"], me["configured"]), ("viewer", False, True))
        self.assertEqual(len(c.get("/api/feed?order=new&limit=100").get_json()["items"]), 9)
        paths = [s["path"] for s in c.get("/api/sections").get_json()["sections"]]
        self.assertIn("Travel/Norway", paths)
        self.assertNotIn("Private", paths)
        key = item_named("IMG_0004.HEIC")["key"]
        self.assertEqual(c.get(f"/m/{PIPELINE}/{key}/t.webp").status_code, 200)

    def test_nothing_hidden_is_reachable_without_the_admin_password(self):
        secret = item_named("IMG_0005.jpg")
        private = section_ids("hidden")["Private"]
        c = self.client()
        for url in ("/api/feed?realm=hidden", "/api/sections?realm=hidden",
                    f"/api/feed?realm=hidden&section={private}"):
            self.assertEqual(c.get(url).status_code, 403, url)
        self.assertEqual(c.get(f"/api/feed?section={private}").get_json()["items"], [],
                         "a hidden section's id must not work on the visible wall")
        self.assertEqual(c.get(f"/api/item/{secret['id']}").status_code, 404)
        for name in ("t.webp", "m.webp", "l.webp"):
            self.assertEqual(c.get(f"/m/{PIPELINE}/{secret['key']}/{name}").status_code, 404,
                             "knowing the address must not be enough")
        self.assertEqual(c.get("/api/admin/status").status_code, 403)
        every = json.dumps(c.get("/api/feed?limit=100").get_json()) + json.dumps(c.get("/api/sections").get_json())
        self.assertNotIn(secret["key"], every)
        self.assertNotIn("Private", every)

    def test_the_admin_password_opens_the_hidden_wall(self):
        secret = item_named("IMG_0005.jpg")
        c = self.client(ADMIN)
        self.assertTrue(c.get("/api/me").get_json()["admin"])
        self.assertEqual(len(c.get("/api/feed?realm=hidden&limit=100").get_json()["items"]), 2)
        self.assertEqual(len(c.get("/api/feed?realm=visible&limit=100").get_json()["items"]), 9)
        self.assertEqual(c.get(f"/m/{PIPELINE}/{secret['key']}/t.webp").status_code, 200)
        self.assertEqual(c.get(f"/api/item/{secret['id']}").get_json()["realm"], "hidden")
        c.post("/api/logout", headers={"X-Waterfall": "1"})
        self.assertEqual(c.get("/api/feed?realm=hidden").status_code, 403, "locking must lock")

    def test_left_alone_for_half_an_hour_the_admin_is_signed_out(self):
        c = self.client(ADMIN)
        me = c.get("/api/me").get_json()
        self.assertEqual((me["admin"], me["admin_idle"]), (True, 1800))
        self.assertAlmostEqual(me["admin_left"], 1800, delta=3)
        real = time.time
        try:
            # Twenty minutes on, somebody touches the page: the half hour starts again.
            time.time = lambda: real() + 1200
            self.assertAlmostEqual(c.get("/api/me").get_json()["admin_left"], 600, delta=3)
            self.assertEqual(c.post("/api/admin/touch", headers={"X-Waterfall": "1"}).status_code, 200)
            time.time = lambda: real() + 1200 + 1700
            self.assertTrue(c.get("/api/me").get_json()["admin"], "renewed at twenty minutes, so still the admin")
            # Asking for the library's status is not somebody touching the page.
            self.assertEqual(c.get("/api/admin/status").status_code, 200)
            time.time = lambda: real() + 1200 + 1900
            me = c.get("/api/me").get_json()
            self.assertEqual((me["admin"], me["role"], me["admin_left"]), (False, "viewer", 0))
            self.assertEqual(c.get("/api/feed?realm=hidden").status_code, 403)
            self.assertEqual(c.get("/api/admin/status").status_code, 403)
            self.assertEqual(c.post("/api/admin/touch", headers={"X-Waterfall": "1"}).status_code, 403,
                             "once lapsed it cannot be renewed, only signed in to again")
            hidden = item_named("IMG_0005.jpg")["key"]
            self.assertEqual(c.get(f"/m/{PIPELINE}/{hidden}/t.webp").status_code, 404)
        finally:
            time.time = real

    def test_the_health_check_says_how_much_there_is_only_to_the_admin(self):
        # Its count covers both walls, so to a stranger it would give away how
        # much is on the Hidden one.
        stranger = self.client().get("/healthz").get_json()
        self.assertEqual(set(stranger), {"ok", "version"})
        self.assertTrue(stranger["ok"])
        admin = self.client(ADMIN).get("/healthz").get_json()
        self.assertEqual(admin["ready"], library.counts()["ready"])
        self.assertGreater(admin["ready"], len(self.client().get("/api/feed?limit=100").get_json()["items"]))

    def test_the_page_may_not_be_framed_or_load_anything_from_elsewhere(self):
        r = self.client().get("/")
        policy = r.headers["Content-Security-Policy"]
        for needed in ("default-src 'self'", "frame-ancestors 'none'", "object-src 'none'", "base-uri 'none'"):
            self.assertIn(needed, policy)
        self.assertNotIn("unsafe", policy)
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        # ...and the page has to be one that policy allows: no script or style
        # written into it, and nothing fetched from another site.
        page = r.get_data(as_text=True)
        self.assertNotIn("<style", page)
        self.assertNotRegex(page, r"<script(?![^>]*\bsrc=)")
        self.assertNotRegex(page, r"\son[a-z]+\s*=")
        self.assertNotRegex(page, r"(src|href)=\"(https?:)?//")
        self.assertEqual(self.client().get("/api/me").headers["X-Frame-Options"], "DENY")

    def test_a_trackpad_can_scroll_a_sheet_and_the_viewer(self):
        # Found in Firefox on a Mac: two fingers on the trackpad over the
        # settings sheet moved the wall behind it and left the sheet still, and
        # in the viewer moved nothing. The cause was overscroll-behavior on what
        # was under the pointer; the cure is to drop it where the pointer is a
        # mouse or a trackpad and hold the page behind a sheet still instead.
        # No test here can swipe. This only keeps the cure from being undone.
        css = self.client().get("/static/app.css").get_data(as_text=True)
        self.assertRegex(css, r"@media \(hover: hover\) and \(pointer: fine\) \{\s*"
                              r"\.deck, \.sheet \{ overscroll-behavior-y: auto; \}\s*"
                              r"body\.sheet-open \{ overflow: hidden; \}")
        js = self.client().get("/static/app.js").get_data(as_text=True)
        self.assertIn("holdPage(true)", js, "opening a sheet must hold the page behind it")
        self.assertIn("holdPage(false)", js, "and closing it must let go")
        start = js.index("$('backdrop').addEventListener('wheel'")
        beside = js[start:js.index("{ passive: true });", start)]
        self.assertNotIn("preventDefault", beside,
                         "refusing a wheel event left Firefox ignoring every later swipe over the sheet")
        # And after Unlock the admin's menu is opened afresh rather than grown
        # out of the sign-in box in place: in one Firefox on the NAS the grown one
        # would not scroll with two fingers until the page was reloaded.
        unlock = js[js.index("function unlockForm(body)"):js.index("function adminPanel(body)")]
        self.assertIn("openSettings(true);", unlock)
        reopen = js[js.index("function reopenSheet(build)"):js.index("function closeSheet()")]
        self.assertIn("closeSheet();", reopen)
        self.assertIn("openSheet(build, true)", reopen, "afresh, without a second step in the history")
        self.assertIn("if (!again) pushHistory();", js)
        self.assertIn("$('open-settings').addEventListener('click', () => openSettings());", js,
                      "the button must not hand its click to openSettings as 'again'")

    def test_signing_in_as_the_admin_leaves_the_visible_wall_showing(self):
        # Asked for outright: somebody who signs in to add pictures to the
        # Visible wall must not be shown the Hidden one for it. The Hidden wall
        # appears only when the Wall switch in the menu is used. No test here
        # can click; this keeps the sign-in from switching walls again.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        unlock = js[js.index("function unlockForm(body)"):js.index("function wallSwitch()")]
        self.assertNotIn("setRealm", unlock)
        self.assertIn("openSettings(true)", unlock, "it shows the admin menu instead")
        self.assertEqual(js.count("setRealm('hidden')"), 0, "nothing chooses the Hidden wall but the switch")

    def test_the_admin_menus_wall_switch_keeps_the_menu_open(self):
        # Asked for: going between Visible and Hidden from the admin menu must
        # not take the menu away. What follows from a menu that stays: uploads
        # go to the wall now chosen, and the switch can be used again before a
        # wall has arrived. No test here can click (a real browser was used for
        # that); this keeps the pieces from being undone.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        wall = js[js.index("function wallSwitch()"):js.index("function adminPanel(body)")]
        self.assertIn("if (realm === state.realm) return;", wall, "a second tap must not lose the wall's place")
        self.assertIn("setRealm(realm, true);", wall)
        self.assertIn("up.follow();", wall)
        self.assertEqual(js.count("setRealm(realm, true)"), 1, "the admin menu's switch alone keeps a menu open")
        realm = js[js.index("async function setRealm(realm"):js.index("const places = {")]
        self.assertIn("if (!menuStays || target !== realm) { unwindHistory(); closeSheet(); }", realm)
        self.assertIn("if (turn !== state.turn) return;", realm, "only the latest switch finishes")
        keep = js[js.index("function keepPlace()"):js.index("function writeHiddenPlace()")]
        self.assertLess(keep.index("if (state.arriving) return;"), keep.index("places[state.realm] ="),
                        "a wall not all here must not replace the place kept for it")
        upload = js[js.index("function uploadPanel()"):js.index("function passwordForm()")]
        follow = upload[upload.index("up.follow = () => {"):]
        self.assertLess(follow.index("if (chosen || picking) return;"), follow.index("realm = state.realm;"),
                        "a destination chosen by hand is never moved")
        self.assertIn("wanted === state.realm && !state.arriving", upload, "never the other wall's folders")

    def test_leaving_with_the_hidden_wall_up_puts_the_visible_one_back(self):
        # Asked for: leaving Waterfall for another app, the Home Screen or a
        # locked phone, or closing it, must not leave the Hidden wall up for
        # whoever opens it next; and the Hidden wall comes back as it was, from
        # the Wall switch, while the admin is still signed in. No test here can
        # leave a page (scripts/browsers/walls.py does, in a real browser); this
        # keeps the pieces from being undone.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        hook = "document.addEventListener('visibilitychange', () => { if (document.hidden) leftWaterfall(); });"
        self.assertIn(hook, js)
        self.assertIn("window.addEventListener('pagehide', leftWaterfall);", js)
        left = js[js.index("function leftWaterfall()"):js.index(hook)]
        self.assertIn("if (state.realm === 'hidden') setRealm('visible');", left)
        # Everything that takes the Hidden wall off the screen happens before the
        # first wait for the server: a phone puts the page to sleep straight away.
        realm = js[js.index("async function setRealm(realm"):js.index("const places = {")]
        wait = realm.index("await ")
        for step in ("keepPlace()", "closeViewer(true)", "closeSheet()", "return showPlace(place)", "clearWall()"):
            self.assertLess(realm.index(step), wait, step)
        show = js[js.index("async function showPlace(place)"):js.index("function goBackTo(place)")]
        self.assertLess(show.index("resetWall(place)"), show.index("await "), "a place kept is drawn with no wait")
        # What is written down on the device is where the wall was, never what was on it.
        write = js[js.index("function writeHiddenPlace()"):js.index("function readHiddenPlace()")]
        self.assertEqual(re.findall(r"\b(items|sections|tags|totals|keys?)\b", write), ["items", "items"],
                         "the items only counted")
        self.assertIn("until: lastActive + idleLimit()", write)
        # ...and it is forgotten when the sign-in ends, however it ends.
        me = js[js.index("async function refreshMe()"):js.index("const murl =")]
        self.assertIn("if (!state.me.admin) forgetHiddenPlace();", me)
        self.assertIn("if (state.realm === 'hidden' && !isAdmin()) return forgetHiddenPlace();", js)
        fresh = js[js.index("const freshen ="):]
        self.assertIn("if (state.realm === 'hidden' && !isAdmin()) return setRealm('visible');", fresh,
                      "a sign-in that ran out on the server takes the Hidden wall down too")
        self.assertIn("history.scrollRestoration = 'manual'", js,
                      "or going back through the steps moves the wall from where it was put back")

    def test_only_the_admin_is_offered_a_key_photo_and_on_either_wall(self):
        # Asked for outright: choosing a key photo is for the admin, on both
        # walls. Anyone else sees the picture chosen and nothing else of it.
        # The server refuses everyone else (TestKeyPhoto); this keeps the page
        # from offering it to them, or from offering it on one wall only.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        details = js[js.index("$('viewer-info').addEventListener('click'"):js.index("// ------------------------------------------------------------ sections --")]
        self.assertIn("const keying = d.live && isAdmin();", details)
        self.assertIn("['Key photo', !keying ? null", details)
        self.assertIn("if (keying && slide) {", details)
        self.assertIn("['Clip as taken', keying && s.clip", details)
        self.assertEqual(details.count("Change the key photo"), 1)
        opener = js[js.index("async function openKeyer(index)"):js.index("function closeKeyer()")]
        self.assertIn("!isAdmin()", opener)
        for code in (opener, details):
            self.assertNotIn("state.realm", code, "neither wall is left out")
            self.assertNotIn("'hidden'", code)

    def test_a_photo_is_always_named_through_its_key_photo(self):
        # A Live Photo shown by a moment of its clip has that moment's own
        # copies: every place the page names a photo's picture has to ask
        # photoUrl, or that place would go on showing the still.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        self.assertEqual(js.count("'t.webp'") + js.count("'l.webp'"), 0)
        self.assertEqual(js.count("'m.webp'"), 1, "a video's poster only, which no key photo replaces")
        self.assertGreaterEqual(js.count("photoUrl("), 8)

    def test_only_the_admin_can_start_the_auto_scroll_and_its_moves_are_nobodys_touch(self):
        # Asked for outright: the auto-scroll is the admin's to
        # start, and when the admin's half hour runs out it carries on on the
        # Visible wall and stops on the Hidden one. No test here can watch it
        # run (scripts/browsers/auto-scroll.py does, in a real browser); this
        # keeps the pieces that carry those promises from being undone.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        panel = js[js.index("function adminPanel(body)"):js.index("async function renderStatus(")]
        self.assertIn("body.appendChild(autoPanel(tileNearTop));", panel)
        # ...and at the very top of an item's (i), above its name, for the
        # admin alone, starting from that item (asked for: to start from
        # anywhere in the stream).
        details = js[js.index("$('viewer-info').addEventListener('click'"):js.index("// ------------------------------------------------------------ sections --")]
        here = "if (isAdmin()) body.append(el('h3', 'first', 'Auto-scroll'), autoPanel(() => state.current));"
        self.assertIn(here, details)
        self.assertLess(details.index(here), details.index("body.appendChild(el('h2', '', d.name));"))
        self.assertEqual(js.count("autoPanel("), 3, "declared once, and made in those two places only")
        self.assertEqual(js.count("'Start auto-scroll'"), 1)
        self.assertEqual(js.count("startAuto("), 2, "declared once and called from that menu once")
        start = js[js.index("function startAuto(index)"):js.index("function stopAuto()")]
        self.assertIn("if (!isAdmin()", start)
        # Leaving the viewer, however it is left (Back, a section, the other
        # wall, the gate), stops it.
        close = js[js.index("function closeViewer(silent)"):js.index("function pushHistory()")]
        self.assertIn("stopAuto();", close)
        # Its own moves do not renew the admin's sign-in...
        note = js[js.index("function noteActivity(event)"):js.index("let leaving = false;")]
        self.assertIn("event.type === 'scroll' && performance.now() < auto.quietUntil", note)
        self.assertIn("auto.quietUntil = performance.now() +", js)
        section = js[js.index("// ----------------------------------------------------------- auto-scroll --"):
                     js.index("// -------------------------------------------------------------- sheets --")]
        self.assertNotIn("noteActivity", section)
        self.assertNotIn("/api/admin/touch", section)
        self.assertNotIn("lastActive", section)
        # ...and when it runs out, only the Visible wall carries on.
        idle = js[js.index("async function leaveAdminIfIdle()"):js.index("setInterval(leaveAdminIfIdle")]
        self.assertIn("else if (auto.running && state.realm === 'visible' && $('sheet').hidden) return;", idle)
        self.assertIn("else await setRealm('visible');", idle)
        realm = js[js.index("async function setRealm(realm"):js.index("const places = {")]
        self.assertIn("closeViewer(true)", realm, "putting the wall back closes the viewer, which stops it")

    def test_nobody_but_the_admin_sees_any_sign_of_the_auto_scroll(self):
        # Asked for outright: for anyone not signed in as the admin the page
        # does not change at all. The HTML everyone is sent says nothing of it;
        # its button is made by the script only once the admin starts it, and
        # shown only while the admin is signed in (once the sign-in runs out on
        # the Visible wall it carries on with nothing on the screen); and its
        # settings are stored apart, only when the admin changes one.
        html = self.client().get("/").get_data(as_text=True)
        self.assertNotRegex(html, r"(?i)auto-?scroll|viewer-auto|pill auto|>Auto<")
        js = self.client().get("/static/app.js").get_data(as_text=True)
        defaults = js[js.index("const DEFAULTS = {"):js.index("const prefs =")]
        self.assertNotRegex(defaults, r"(?i)\bauto[A-Z]?\w*:")
        self.assertNotRegex(js, r"prefs\.auto|prefs\[key\]", "the auto-scroll's settings are not everyone's")
        draw = js[js.index("function drawAuto()"):js.index("// \"Slow pan and zoom on photos\"")]
        self.assertIn("if (!autoPillMade && !(auto.running && isAdmin())) return;", draw)
        self.assertIn("pill.hidden = !auto.running || !isAdmin();", draw)
        self.assertEqual(js.count("autoPill()"), 2, "made in one place, asked for from drawAuto only")

    def test_the_auto_scroll_finishes_the_play_under_way_and_waits_for_the_best_copy(self):
        # Asked for: a video shorter than the time plays again until the
        # time is up, and the play under way then is finished (five minutes and
        # a two-minute video: three plays); a longer one plays once. "Wait for
        # full quality" asks for the best copy there is.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        plays = js[js.index("function neededPlays(video)"):js.index("function autoEnded(")]
        self.assertIn("Math.max(1, Math.ceil(autoMs() / 1000 / length - 0.05))", plays)
        # The same arithmetic, here, on the owner's examples and on the slack it allows.
        needed = lambda minutes, length: max(1, math.ceil(minutes * 60 / length - 0.05))
        self.assertEqual(needed(5, 120), 3)
        self.assertEqual(needed(5, 60), 5)
        self.assertEqual(needed(5, 60.03), 5)
        self.assertEqual(needed(5, 59.97), 5)
        self.assertEqual(needed(1, 600), 1, "longer than the time: once, whole")
        self.assertEqual(js.count("autoMinutes() * 60000"), 1, "whole minutes, as asked")
        build = js[js.index("function buildSlide(index)"):js.index("const mainVideo =")]
        self.assertIn("const size = autoFull() && (index !== state.current || whole.item === item) ? autoSize(item) : 'auto';",
                      build, "the best that arrives in time; the video it starts on, which had no time, as the link carries")
        self.assertIn("video.preload = autoFull() && index !== state.current ? 'none' : 'metadata';", build)
        self.assertIn("if (!wholeInto(video, item)) video.src = videoSource(item, size);", build)
        self.assertIn("const size = prefs.photoHigh || autoFull() ? 'l' : 'm';", build)
        self.assertIn("const autoFull = () => auto.running && autoPrefs.wait;", js)
        # A video waited for is ready once its first ten seconds are here: a
        # browser fetches no further ahead of a paused video and never calls it
        # ready to play through (seen in Chrome: twelve seconds, then nothing).
        self.assertIn("if (video.readyState >= 3 && have >= Math.min(10, length) - 0.25) return true;", js)
        # And beyond that, asked for: the whole of the next video fetched into
        # memory and played from there, up to 150 MB, only while waiting for
        # full quality; at most two held, each let go of with its slide; one
        # that will not play, the ordinary way.
        whole = js[js.index('// "Wait for full quality", for a video'):js.index("function autoNext()")]
        fetch = whole[whole.index("function fetchWhole()"):]
        self.assertIn("if (!autoFull() || !item || (video && video.dataset.whole)) return;", fetch)
        self.assertIn("fetch(murl(item, `v/${rung}.m4s`), { signal: ctrl.signal })", fetch)
        self.assertIn("size > WHOLE_MAX", fetch)
        self.assertIn("const WHOLE_MAX = 150e6;", js)
        self.assertIn("whole.state = 'skip';", fetch)
        self.assertIn("if (video.dataset.whole) return true;", js)
        drop = js[js.index("function dropSlide(index)"):js.index("function renderWindow()")]
        self.assertIn("if (player) giveBackPlayer(player);", drop)
        self.assertIn("letGoWhole(video);", js[js.index("function giveBackPlayer(video)"):js.index("function buildSlide(index)")],
                      "the slide's player, handed back, lets go of it (since 0.8.3)")
        begin = js[js.index("function autoBegin(index)"):js.index("function neededPlays(video)")]
        self.assertIn("if (i === index || i === target || !held) continue;", begin)
        stop = js[js.index("function stopAuto()"):js.index("function autoBegin(index)")]
        self.assertIn("stopWhole();", stop)
        # Never stuck for good: at most one more turn of the time; and what is
        # still on its way then plays as it arrives, at the size the link carries.
        self.assertIn("if (!autoPrefs.wait || auto.shown - auto.doneAt >= autoMs()) {", js)
        self.assertIn("if (item && was === 'loading') plainSource(item, 'auto');", whole)

    def test_waiting_for_full_quality_fetches_the_next_video_early_at_a_size_that_arrives(self):
        # Reported: after two minutes of a photo the next video still was not
        # ready, on a link the page measured at 0.2 to 0.4 MB/s.
        # Imitated at 0.3 MB/s: the top size of a 21-second video (24 MB)
        # did not arrive in the two minutes, while two other videos of the deck
        # took shares of the link; all of it was then thrown away and the video
        # streamed from nothing at a size the link cannot carry.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        whole = js[js.index('// "Wait for full quality", for a video'):js.index("function autoNext()")]
        # 1. It looks past the photos: the next video, wherever it is.
        target = whole[whole.index("function wholeTarget()"):whole.index("function autoSecondsTo(")]
        self.assertIn("for (let i = state.current + 1; i < state.items.length; i++) if (state.items[i].k === 'v') return i;", target)
        begin = js[js.index("function autoBegin(index)"):js.index("function neededPlays(video)")]
        self.assertIn("const target = wholeTarget();", begin)
        # 2. The time it has: each item until then (a video, its plays), less
        # what has gone, and the one more turn the auto-scroll waits.
        until = whole[whole.index("function autoSecondsTo("):whole.index("function wholeRung(")]
        self.assertIn("playsFor(item.d) * item.d : turn", until)
        self.assertIn("let seconds = turn - auto.shown / 1000;", until)
        self.assertIn("for (let i = state.current; i < target; i++) seconds += span(state.items[i]);", until)
        # 3. The size: the largest that arrives in that time, a fifth spare,
        # from the bytes the feed lists; the top one when nothing is known.
        rung = whole[whole.index("function wholeRung("):whole.index("function letGoWhole(")]
        self.assertIn("r.bytes <= WHOLE_MAX && r.bytes <= rate * seconds * 0.8", rung)
        self.assertIn("if (!rate || !rungs.length || rungs.some((r) => !r.bytes)) return topRung(item);", rung)
        self.assertIn("startWhole(item, wholeRung(item, wholeRate, autoSecondsTo(index)), 0);", whole)
        # The same arithmetic on such a link: a photo of one minute before a
        # 28-second video, at 0.3 MB/s, leaves two minutes; its 1080 copy
        # (17 MB) fits in them, its top size (32 MB) does not.
        sizes = {"360": 2.2e6, "540": 4.5e6, "720": 8.7e6, "1080": 17.2e6, "1440": 32.3e6}
        pick = lambda rate, seconds: ([r for r, b in sizes.items() if b <= rate * seconds * 0.8] or ["360"])[-1]
        self.assertEqual(pick(0.3e6, 120), "1080")
        self.assertEqual(pick(0.3e6, 180), "1440", "with one more photo before it")
        self.assertEqual(pick(1.5e6, 120), "1440", "a good day")
        # 4. It looks at its own speed every eight seconds: late, it starts
        # again smaller if that arrives sooner; the first time, larger if that
        # fits and little of this one is here.
        start = whole[whole.index("function startWhole("):]
        self.assertIn("if (now - looked < 8000) continue;", start)
        self.assertIn("wholeRate = (got - firstBytes) / ((now - first) / 1000);", start)
        # Never held twice over: gathered into blobs of 8 MB as it comes.
        self.assertIn("if (loose >= 8e6) { held.push(new Blob(parts)); parts = []; loose = 0; }", start)
        self.assertIn("whole.blob = new Blob([...held, ...parts], { type: 'video/mp4' });", start)
        self.assertIn("const late = (size - got) / wholeRate > seconds * 0.9;", start)
        self.assertIn("const sooner = Number(fits) < Number(rung) && rungBytes(item, fits) < size - got;", start)
        self.assertIn("const better = !tries && Number(fits) > Number(rung) && got < size / 3;", start)
        self.assertIn("if (late ? sooner : better) return fits;", start)
        # 5. Nothing else fetches meanwhile: no video of the deck but the one
        # on screen and the one fetched whole, and not the ordinary preload.
        self.assertIn("if (!held.dataset.whole && !(autoFull() && held.preload !== 'none')) continue;", begin)
        self.assertIn("held.preload = autoFull() ? 'none' : 'metadata';", begin)
        ahead = js[js.index("function preloadAhead()"):js.index("function currentVideo()")]
        self.assertIn("if (video && prefs.ahead > 0 && !autoFull() && video.preload !== 'auto') {", ahead)
        into = whole[whole.index("function wholeInto("):whole.index("function plainSource(")]
        self.assertIn("if (!autoFull() || whole.item !== item || whole.state === 'skip') return false;", into)
        self.assertIn("video.preload = 'none';", into)
        # 6. Moving on without all of it, the download stops first, so the
        # video is given its source before it is played.
        may = js[js.index("function autoMayMove()"):js.index('// "Wait for full quality", for a video')]
        self.assertIn("if (whole.state === 'loading' && whole.item === state.items[autoNextIndex()]) stopWhole();", may)

    def test_the_auto_scroll_plays_a_video_again_without_sending_it_back_after_it_ends(self):
        # Reported (in Firefox): the first play smooth, then about
        # fifteen seconds of spinner before every play after it, at home and
        # away. Measured in Firefox 160 on this Mac: a video played from memory
        # and sent back to the start after it has ended sits exactly fifteen
        # seconds before playing; its own loop, and its source given again,
        # start at once. So a video goes round by itself while another play is
        # sure to follow (or while the next item is awaited), each time round
        # counted; only a play that may be its last ends.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        begin = js[js.index("function autoBegin(index)"):js.index("function neededPlays(video)")]
        self.assertIn("if (video) autoLoop(video);", begin)
        self.assertNotIn("video.loop = false", begin)
        rules = js[js.index("function autoLoop(video)"):js.index("function autoTick()")]
        self.assertIn("video.loop = auto.done || auto.plays + 1 < neededPlays(video);", rules)
        ended = rules[rules.index("function autoEnded("):rules.index("function autoLooped(")]
        self.assertIn("if (autoPlayed(video)) return;", ended)
        self.assertIn("fromStart(video);", ended)
        self.assertNotIn("currentTime = 0", ended, "never sent back once it has ended")
        start = rules[rules.index("function fromStart(video)"):]
        self.assertIn("if (video.dataset.whole) video.src = video.dataset.whole;", start)
        build = js[js.index("function buildSlide(index)"):js.index("const mainVideo =")]
        self.assertIn("autoLooped(video);", build)
        one = js[js.index("function autoNext()"):js.index("let autoPillMade")]
        self.assertIn("if (video) fromStart(video);", one)
        self.assertNotIn("currentTime = 0", one)
        # Going round is told by the time jumping from near the end to near the
        # start. Firefox calls these files' length unknown (Infinity) while it
        # streams them, so the length is the library's then, as for the plays.
        looped = rules[rules.index("function autoLooped("):rules.index("function fromStart(")]
        self.assertIn("const length = playLength(video);", looped)
        self.assertNotIn("video.duration", looped)
        self.assertIn("isFinite(video.duration) && video.duration > 0 ? video.duration : (item && item.d) || 0",
                      js[js.index("function playLength(video)"):js.index("function playsFor(length)")])
        went_round = lambda was, now, length: now < was and was > length - 1.5 and now < min(1.5, length / 2)
        self.assertTrue(went_round(11.814, 0.023, 12.0), "seen in Firefox, a 12-second video going round")
        self.assertTrue(went_round(1.9, 0.1, 2.0), "a two-second one")
        self.assertFalse(went_round(11.534, 11.814, 12.0), "playing on")
        self.assertFalse(went_round(9.0, 3.0, 12.0), "dragged back part way: not a play")
        # The count, as before: a 12-second video in one minute plays five
        # times; the first four go round, the fifth ends and the move follows.
        needed = lambda minutes, length: max(1, math.ceil(minutes * 60 / length - 0.05))
        loops = [plays + 1 < needed(1, 12.03) for plays in range(needed(1, 12.03))]
        self.assertEqual(loops, [True, True, True, True, False])
        self.assertEqual([plays + 1 < needed(1, 70) for plays in range(needed(1, 70))], [False], "a longer one: once, ending")

    def test_the_sound_choice_carries_from_video_to_video(self):
        # Reported: sound turned on for a video was off again at the next one,
        # by a swipe or by the auto-scroll, a photo between or not. On an
        # iPhone a video player may start with sound only if a tap started it
        # or it was made during a tap, and the viewer made a new player for
        # every video, during a swipe or the auto-scroll's own move. So the
        # deck's players are made during taps and used again. Proven in Safari's
        # engine held to the iPhone's rule (scripts/browsers/webkit-sound.swift);
        # this keeps the pieces from being undone.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        players = js[js.index("const PLAYERS = "):js.index("function buildSlide(index)")]
        self.assertIn("for (const type of ['touchend', 'pointerup', 'click', 'keydown'])", players)
        self.assertIn("document.addEventListener(type, makePlayers, { capture: true, passive: true });", players,
                      "made before the tap's own handler builds any slide")
        self.assertIn("video.madeInTap = true;", players)
        self.assertIn("if (video.madeInTap && players.length < PLAYERS) players.push(video);", players,
                      "a player made outside a tap is never kept: it could not sound")
        self.assertIn("video.use.abort();", players, "a player's listeners end with its slide")
        self.assertIn("video.removeAttribute('src'); video.load();", players, "and its decoder is given back")
        build = js[js.index("function buildSlide(index)"):js.index("const mainVideo =")]
        self.assertIn("const video = takePlayer();", build)
        self.assertNotIn("el('video')", build)
        self.assertEqual(build.count("video.addEventListener("), 6)
        self.assertEqual(build.count(", use);"), 6, "every listener of a slide's player ends with its use")
        drop = js[js.index("function dropSlide(index)"):js.index("function renderWindow()")]
        self.assertIn("if (player) giveBackPlayer(player);", drop)
        # Its other listeners, and a refusal that comes back after the player
        # has gone to another slide, leave that slide alone.
        self.assertEqual(js.count("{ once: true, signal: video.use.signal }"), 2, "setVideoSize, and the whole video's error")
        play = js[js.index("function playCurrent(video, slide)"):js.index("function setVideoSize(choice)")]
        self.assertIn("const still = () => video.use === use && Number(slide.dataset.index) === state.current;", play)
        self.assertEqual(play.count("if (!still()) return;"), 2)
        self.assertIn("{ once: true, signal: use.signal }", play)
        self.assertIn("video.muted = !state.wantSound;", play, "every video starts as the button was left")
        self.assertIn("if (video.use !== use || Number(slide.dataset.index) === state.current) return;",
                      js[js.index("auto.warmed = video;"):js.index("const WHOLE_MAX")])
        # One tap on the button always changes what it shows, also when a phone
        # made a video start silent against the choice (it took two taps).
        sound = js[js.index("$('viewer-sound').addEventListener('click'"):js.index("$('viewer-section').addEventListener")]
        self.assertIn("state.wantSound = !$('viewer-sound').classList.contains('on');", sound)
        self.assertNotIn("state.wantSound = !state.wantSound", sound)
        self.assertEqual(js.count("state.wantSound = "), 1, "nothing else changes the choice: photos between leave it")

    def test_the_admins_menu_is_in_the_order_asked_for(self):
        # Asked for (admin only): the Wall at the very top, above Video
        # quality; after auto-scroll, adding photos and videos, then the
        # library, then passwords, then Log out of admin, and the version last
        # of all. Gone for everyone: the place names' credit (it travels with
        # the data); gone for the admin: the explanations under Log out and
        # under an unset viewing password.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        menu = js[js.index("function openSettings(again = false)"):js.index("function unlockForm(body)")]
        self.assertLess(menu.index("if (isAdmin()) body.appendChild(wallSwitch());"), menu.index("'Video quality'"))
        admin = menu[menu.index("if (isAdmin()) {"):menu.index("return;\n      }")]
        self.assertEqual([admin.index(x) for x in ("rows([['Link', speed]])", "adminPanel(body);", "rows([version])")],
                         sorted(admin.index(x) for x in ("rows([['Link', speed]])", "adminPanel(body);", "rows([version])")))
        self.assertIn("body.appendChild(rows([['Link', speed], version]));", menu, "everyone else's, as before")
        panel = js[js.index("function adminPanel(body)"):js.index("async function renderStatus(")]
        order = ["'Auto-scroll'", "'Adding photos and videos'", "'Library'", "'Passwords'", "'Log out of admin'"]
        self.assertEqual([panel.index(x) for x in order], sorted(panel.index(x) for x in order))
        self.assertNotIn("wallSwitch", panel)
        for gone in ("'Place names'", "GeoNames (geonames.org)", "'Logging out shows the site", "'No viewing password"):
            self.assertNotIn(gone, js)
        self.assertEqual(js.count("wallSwitch()"), 2, "declared, and made at the top of the admin's menu only")

    def test_an_items_town_opens_the_album_of_that_town(self):
        # Asked for: the nearest named town under the file name, before
        # Section, as a button that shows every photo taken there.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        details = js[js.index("$('viewer-info').addEventListener('click'"):js.index("// ------------------------------------------------------------ sections --")]
        button = "const city = el('button', 'linkish city', d.place);"
        self.assertLess(details.index("body.appendChild(el('h2', '', d.name));"), details.index(button))
        self.assertLess(details.index(button), details.index("['Section', section]"))
        self.assertIn("city.addEventListener('click', () => setCity(d.place));", details)
        city = js[js.index("function setCity(city)"):js.index("$('order').addEventListener")]
        for line in ("state.section = null;", "state.tag = null;", "state.city = city;", "resetWall();"):
            self.assertIn(line, city)
        self.assertIn("if (state.city !== null) query.set('place', state.city);", js)
        self.assertIn("$('title-text').textContent = state.city !== null ? state.city", js)
        # Every other way of choosing what the wall shows leaves the album.
        self.assertGreaterEqual(js.count("state.city = null;"), 3, "a section, a tag, another wall")
        self.assertIn("add(state.section === null && state.tag === null && state.city === null, 'Everything',", js)
        keep = js[js.index("function keepPlace()"):js.index("function writeHiddenPlace()")]
        self.assertIn("city: state.city, cityTotals: state.cityTotals,", keep, "kept with each wall's place")
        write = js[js.index("function writeHiddenPlace()"):js.index("function readHiddenPlace()")]
        self.assertLess(write.index("if (place.city) {"), write.index("localStorage.setItem("),
                        "a Hidden album by town is never written on the phone: a town is something of what was on it")
        self.assertNotIn("city", write[write.index("localStorage.setItem("):])
        self.assertIn("city: place.city || null,", js[js.index("async function showPlace(place)"):js.index("function goBackTo(place)")])

    def test_the_slow_pan_and_zoom_moves_steadily_and_never_shows_an_edge(self):
        # Asked for: smoother, "perhaps moving a little faster". One leg every
        # twenty seconds whatever the item's time, eased at both ends, each leg
        # starting where the last one stopped; turned a fiftieth of a degree so
        # the picture is drawn between pixels instead of stepping a whole one.
        js = self.client().get("/static/app.js").get_data(as_text=True)
        drift = js[js.index("const DRIFT_LEG = 20000;"):js.index("function stopDrift(slide, undo)")]
        self.assertNotIn("autoMs()", drift, "the pace no longer stretches with the minutes")
        self.assertIn("{ duration: DRIFT_LEG, easing: 'ease-in-out', fill: 'forwards' }", drift)
        self.assertIn("return 'translate3d(0%, 0%, 0) scale(1) rotate(0deg)';", drift, "it sets off from the whole photo")
        self.assertIn("const s = 1.04 + Math.random() * 0.12;", drift)
        self.assertIn("const room = (s - 1) * 100 - 0.6;", drift)
        self.assertIn("const x = -(0.3 + Math.random() * room), y = -(0.3 + Math.random() * room);", drift)
        self.assertIn("scale(${s.toFixed(3)}) rotate(0.02deg)`;", drift)
        self.assertIn("from = to;", drift)
        self.assertIn("if (drifts.get(slide) !== drift) return;", drift)
        # The edge, here: a pose covers the screen if it is slid no further than
        # it is enlarged, and the turn moves a far corner by less than the
        # sliver kept back (0.3 per cent of the other side). Every pose is
        # checked at its tightest, on screens from a phone to a wide monitor;
        # a leg between two such poses keeps to them all the way.
        turn = math.radians(0.02)
        for width, height in ((393, 852), (375, 812), (852, 393), (1440, 900), (2560, 1440), (3440, 1440)):
            for s in (1.04, 1.10, 1.16):
                room = (s - 1) * 100 - 0.6
                for x in (-0.3, -(0.3 + room)):
                    self.assertLessEqual(x, 0)
                    self.assertGreaterEqual(x + (s - 1) * 100, 0, (width, height, s, x))
                    near, far = -x / 100 * width, (x + (s - 1) * 100) / 100 * width
                    self.assertGreater(min(near, far), turn * s * height, (width, height, s, x))
                    self.assertGreater(0.003 * height, turn * s * width, (width, height, s))

    def test_the_admin_page_is_told_what_a_look_found_and_what_a_check_found(self):
        c = self.client(ADMIN)
        found = c.get("/api/admin/status").get_json()["worker"]
        self.assertIn("checked", found)
        self.assertIn("last_scan", found)
        from waterfall.app import worker
        was = worker._check
        try:
            worker._check = False
            self.assertEqual(c.post("/api/admin/rescan", json={}, headers={"X-Waterfall": "1"}).status_code, 200)
            self.assertFalse(worker._check, "the look an upload asks for when it ends")
            self.assertEqual(c.post("/api/admin/rescan", json={"check": True}, headers={"X-Waterfall": "1"}).status_code, 200)
            self.assertTrue(worker._check, "the button on the admin page")
        finally:
            worker._check = was
        # The page is told which build the server would hand out now, and
        # which one it is itself, so that one left open across an update can
        # load itself again instead of running old code under a new number.
        build = c.get("/api/me").get_json()["build"]
        self.assertTrue(build.startswith(c.get("/api/me").get_json()["version"] + "-"))
        self.assertIn(f'<body data-build="{build}">', c.get("/").get_data(as_text=True))
        js = c.get("/static/app.js").get_data(as_text=True)
        self.assertIn("state.me.build === BUILD", js)
        self.assertIn("api('/api/admin/rescan', { check: true })", js)
        self.assertIn("No answer came back.", js, "an upload that hears nothing does not blame the connection")

    def test_a_request_far_larger_than_a_password_is_refused(self):
        from waterfall.app import MAX_BODY
        r = self.client().post("/api/login", data=b"x" * (MAX_BODY + 1),
                               headers={"X-Waterfall": "1", "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413)

    def test_signing_out_needs_our_own_header(self):
        c = self.client(ADMIN)
        self.assertEqual(c.post("/api/logout").status_code, 400)       # as a foreign page would
        self.assertTrue(c.get("/api/me").get_json()["admin"])

    def test_a_proxy_is_believed_only_when_one_is_named(self):
        from waitress.adjustments import Adjustments
        from waterfall.app import MAX_BODY, serve_options
        plain = serve_options()
        self.assertNotIn("trusted_proxy", plain)
        # One piece of an upload is the most anyone can make the server read,
        # and the number of connections bounds how many of those at once.
        self.assertEqual(plain["max_request_body_size"], uploads.PIECE + MAX_BODY)
        self.assertLessEqual(plain["connection_limit"] * plain["max_request_body_size"], 256 * 1024 * 1024)
        config.TRUSTED_PROXY = "172.17.0.1"
        try:
            behind = serve_options()
        finally:
            config.TRUSTED_PROXY = ""
        self.assertEqual(behind["trusted_proxy"], "172.17.0.1")
        self.assertTrue(behind["clear_untrusted_proxy_headers"])
        for options in (plain, behind):                 # the web server accepts them as written
            self.assertEqual(Adjustments(**{**options, "port": 0}).max_request_body_size, uploads.PIECE + MAX_BODY)

    def test_wrong_password_and_setup_cannot_be_repeated(self):
        c = self.client()
        r = c.post("/api/login", json={"password": "nope"}, headers={"X-Waterfall": "1"})
        self.assertEqual(r.status_code, 401)
        r = c.post("/api/setup", json={"admin": "takeover-attempt"}, headers={"X-Waterfall": "1"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(auth.check(ADMIN, "x"), "admin")

    def test_an_optional_viewing_password_closes_the_wall(self):
        auth.set_passwords(None, VIEWER)
        c = self.client()
        self.assertIsNone(c.get("/api/me").get_json()["role"])
        key = item_named("IMG_0004.HEIC")["key"]
        for url in ("/api/feed", "/api/sections", f"/m/{PIPELINE}/{key}/t.webp"):
            self.assertEqual(c.get(url).status_code, 401, url)
        v = self.client(VIEWER)
        self.assertEqual(v.get("/api/feed").status_code, 200)
        self.assertEqual(v.get("/api/feed?realm=hidden").status_code, 403)

    def test_changes_need_the_admin_and_our_own_header(self):
        it = item_named("IMG_0001.HEIC")
        viewer, admin = self.client(), self.client(ADMIN)
        for url, body in (("/api/admin/rescan", {}), ("/api/admin/passwords", {"admin": "hijack-it"}),
                          ("/api/admin/tag", {"id": it["id"], "tag": "x", "on": True})):
            self.assertEqual(viewer.post(url, json=body, headers={"X-Waterfall": "1"}).status_code, 403, url)
        r = admin.post("/api/admin/tag", json={"id": it["id"], "tag": "x", "on": True})   # as a foreign form would
        self.assertEqual(r.status_code, 400)
        r = admin.post("/api/admin/tag", json={"id": it["id"], "tag": "Trip", "on": True}, headers={"X-Waterfall": "1"})
        self.assertEqual(r.get_json()["tags"], ["Trip"])
        self.assertEqual(viewer.get(f"/api/item/{it['id']}").get_json()["tags"], ["Trip"])
        self.assertNotIn("suggest", viewer.get(f"/api/item/{it['id']}").get_json())
        self.assertEqual(len(viewer.get("/api/feed?tag=trip").get_json()["items"]), 1)
        admin.post("/api/admin/tag", json={"id": it["id"], "tag": "Trip", "on": False}, headers={"X-Waterfall": "1"})
        self.assertEqual(viewer.get("/api/feed?tag=trip").get_json()["items"], [])

    def test_media_is_cacheable_forever_and_supports_ranges(self):
        c = self.client()
        photo, video = item_named("IMG_0004.HEIC")["key"], item_named("IMG_0009.MOV")["key"]
        r = c.get(f"/m/{PIPELINE}/{photo}/m.webp")
        self.assertEqual((r.status_code, r.mimetype), (200, "image/webp"))
        self.assertEqual(r.headers["Cache-Control"], "private, max-age=31536000, immutable")
        r = c.get(f"/m/{PIPELINE}/{video}/p.mp4", headers={"Range": "bytes=0-9"})
        self.assertEqual((r.status_code, r.mimetype, len(r.data)), (206, "video/mp4", 10))
        r = c.get(f"/m/{PIPELINE}/{video}/v/540.m4s", headers={"Range": "bytes=0-99"})
        self.assertEqual((r.status_code, len(r.data)), (206, 100))
        self.assertTrue(r.headers["Content-Range"].startswith("bytes 0-99/"))
        self.assertEqual(c.get(f"/m/{PIPELINE}/{video}/v/720.m3u8").mimetype, "application/vnd.apple.mpegurl")

    def test_internal_files_and_other_paths_are_not_served(self):
        c = self.client(ADMIN)
        photo = item_named("IMG_0004.HEIC")["key"]
        for name in ("done.json", "tags.json", "../../waterfall.db", "v/9999.m4s", "x.webp", "v/"):
            self.assertEqual(c.get(f"/m/{PIPELINE}/{photo}/{name}").status_code, 404, name)
        self.assertEqual(c.get(f"/m/{PIPELINE + 1}/{photo}/t.webp").status_code, 404)
        self.assertEqual(c.get(f"/m/{PIPELINE}/{'0' * 24}/t.webp").status_code, 404)
        self.assertEqual(c.get(f"/m/{PIPELINE}/not-a-key/t.webp").status_code, 404)

    def test_master_playlist_follows_minimum_and_link_speed(self):
        c = self.client()
        video = item_named("IMG_0009.MOV")["key"]

        def offered(query):
            text = c.get(f"/m/{PIPELINE}/{video}/v/master.m3u8?{query}").get_data(as_text=True)
            return [line.split(".")[0] for line in text.splitlines() if line.endswith(".m3u8")]

        self.assertEqual(sorted(offered("min=0&bw=100000"), key=int), ["360", "540", "720", "1080"])
        self.assertEqual(offered("min=0&bw=100000")[0], "360", "a slow link starts at the bottom")
        self.assertEqual(offered("min=0&bw=900000000")[0], "1080", "a fast link starts at the top")
        self.assertEqual(sorted(offered("min=720&bw=100000"), key=int), ["720", "1080"],
                         "sizes below the chosen minimum must not be offered at all")
        self.assertEqual(offered("min=4000&bw=100000"), ["1080"], "an impossible minimum still plays")

    def test_details_have_what_the_details_button_promises(self):
        d = self.client().get(f"/api/item/{item_named('IMG_0001.HEIC')['id']}").get_json()
        for field in ("name", "taken_local", "section_path", "place", "width", "height", "size", "meta", "sizes", "tags"):
            self.assertIn(field, d)
        self.assertEqual(d["section_path"], "Travel/Norway")
        self.assertNotIn("rel_path", d)


class TestSmallCopiesOnly(unittest.TestCase):
    """Small copies only. Once an item's small copies are
    checked, the full-size file is removed and a stand-in is left."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="waterfall-small-")
        point_at(os.path.join(cls.dir, "data"), os.path.join(cls.dir, "data", "media"))
        config.KEEP_ORIGINALS = False
        cls.folder = os.path.join(config.MEDIA_DIR, "Visible", "Trip")
        fixtures.photo(os.path.join(cls.folder, "IMG_8001.HEIC"), 1512, 2016, "one", when="2024:05:05 10:00:00")
        fixtures.video(os.path.join(cls.folder, "IMG_8002.mp4"), 640, 360, 2)
        fixtures.photo(os.path.join(cls.folder, "IMG_8003.HEIC"), 1512, 2016, "live", when="2024:05:06 10:00:00")
        fixtures.video(os.path.join(cls.folder, "IMG_8003.MOV"), 640, 480, 2)       # its Live Photo half
        with open(os.path.join(cls.folder, "IMG_8004.jpg"), "wb") as f:
            f.write(b"this is not a picture")
        cls.tally = convert_everything()

    @classmethod
    def tearDownClass(cls):
        config.KEEP_ORIGINALS = True
        point_at(DATA)
        shutil.rmtree(cls.dir, ignore_errors=True)

    def listing(self):
        return sorted(os.listdir(self.folder))

    def test_1_full_size_files_are_gone_and_stand_ins_are_left(self):
        self.assertEqual(self.tally.get("ready"), 3)
        self.assertEqual(self.listing(), ["IMG_8001.HEIC.waterfall.txt", "IMG_8002.mp4.waterfall.txt",
                                          "IMG_8003.HEIC.waterfall.txt", "IMG_8004.jpg"],
                         "converted files become stand-ins; the Live Photo's motion half is not kept; "
                         "a file that FAILED to convert is left exactly as it was")
        with open(os.path.join(self.folder, "IMG_8004.jpg"), "rb") as f:
            self.assertEqual(f.read(), b"this is not a picture")
        with open(os.path.join(self.folder, "IMG_8002.mp4.waterfall.txt"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("stands in for IMG_8002.mp4", text)
        self.assertIn("removed the full-size file", text)
        stub = library.read_stub(os.path.join(self.folder, "IMG_8002.mp4.waterfall.txt"))
        self.assertEqual((stub["kind"], stub["name"]), ("video", "IMG_8002.mp4"))
        # The Live Photo's clip is gone as a file but kept as the still's moving copy.
        still = item_named("IMG_8003.HEIC")
        self.assertTrue(os.path.exists(os.path.join(media.deriv_dir(still["key"]), "live.mp4")))
        self.assertGreater(still["sizes"]["live"], 0)
        self.assertIsNone(library.connect().execute("SELECT 1 FROM items WHERE name='IMG_8003.MOV'").fetchone())

    def test_2_the_items_are_still_there_and_still_play(self):
        from waterfall.app import app
        auth.set_passwords(ADMIN, None)
        c = app.test_client()
        names = {library.item(i, True)["name"] for i in ids("visible")}
        self.assertEqual(names, {"IMG_8001.HEIC", "IMG_8002.mp4", "IMG_8003.HEIC"})
        video = item_named("IMG_8002.mp4")
        self.assertTrue(video["trashed"])
        self.assertEqual(c.get(f"/m/{PIPELINE}/{video['key']}/v/360.m4s", headers={"Range": "bytes=0-9"}).status_code, 206)
        self.assertEqual(c.get(f"/m/{PIPELINE}/{item_named('IMG_8001.HEIC')['key']}/l.webp").status_code, 200)
        counted = library.counts()
        self.assertEqual((counted["trashed"], counted["original_bytes"]), (3, 21),
                         "only the failed file's 21 bytes are still held at full size")
        self.assertGreater(counted["copy_bytes"], 0)

    def test_3_nothing_is_removed_unless_every_copy_is_really_there(self):
        folder = os.path.join(config.MEDIA_DIR, "Visible", "Careful")
        path = fixtures.photo(os.path.join(folder, "IMG_8010.jpg"), 1200, 900, "careful")
        real = library.copies_complete
        library.copies_complete = lambda key, done: False       # as if a copy were missing or short
        try:
            convert_everything()
        finally:
            library.copies_complete = real
        self.assertTrue(os.path.isfile(path), "the full-size file must stay")
        self.assertFalse(os.path.exists(path + config.STUB))
        key = item_named("IMG_8010.jpg")["key"]
        with open(library._done_path(key), encoding="utf-8") as f:
            done = json.load(f)
        self.assertTrue(real(key, done))
        os.truncate(os.path.join(media.deriv_dir(key), "m.webp"), 10)
        self.assertFalse(real(key, done), "a copy that is the wrong size is not a copy")
        shutil.rmtree(folder)               # the tests after this one count what is converted
        convert_everything()

    def test_4_the_index_can_be_rebuilt_from_stand_ins_alone(self):
        before = {library.item(i, True)["name"]: library.item(i, True)["key"] for i in ids("visible")}
        library.close()
        os.remove(config.DB_PATH)
        for extra in ("-wal", "-shm"):
            if os.path.exists(config.DB_PATH + extra):
                os.remove(config.DB_PATH + extra)
        calls = []
        real_photo, real_video = media.make_photo, media.make_video
        media.make_photo = lambda *a, **k: calls.append(os.path.basename(a[0])) or real_photo(*a, **k)
        media.make_video = lambda *a, **k: calls.append(os.path.basename(a[0])) or real_video(*a, **k)
        try:
            convert_everything()
        finally:
            media.make_photo, media.make_video = real_photo, real_video
        after = {library.item(i, True)["name"]: library.item(i, True)["key"] for i in ids("visible")}
        self.assertEqual({n: k for n, k in after.items() if n.startswith("IMG_800")},
                         {n: k for n, k in before.items() if n.startswith("IMG_800")})
        # The broken file is tried again (and fails again); nothing that had
        # been converted is converted a second time, and nothing could be.
        self.assertEqual(set(calls), {"IMG_8004.jpg"})
        # A Live Photo is still one after the index is rebuilt: its clip is
        # recorded beside the copies, not only in the index.
        self.assertGreater(item_named("IMG_8003.HEIC")["sizes"]["live"], 0)
        self.assertEqual(library.counts()["live"], 1)

    def test_5_moving_or_deleting_the_stand_in_moves_or_deletes_the_item(self):
        hidden = os.path.join(config.MEDIA_DIR, "Hidden", "Away")
        os.makedirs(hidden)
        os.replace(os.path.join(self.folder, "IMG_8001.HEIC.waterfall.txt"),
                   os.path.join(hidden, "Renamed.HEIC.waterfall.txt"))
        convert_everything()
        self.assertNotIn("IMG_8001.HEIC", {library.item(i, True)["name"] for i in ids("visible")})
        self.assertEqual([library.item(i, True)["name"] for i in ids("hidden")], ["Renamed.HEIC"])
        os.remove(os.path.join(hidden, "Renamed.HEIC.waterfall.txt"))
        convert_everything()
        self.assertEqual(ids("hidden"), [])

    def test_6_a_full_size_file_put_back_is_recognised_and_removed_again(self):
        again = fixtures.video(os.path.join(self.folder, "IMG_8002.mp4"), 640, 360, 2)
        self.assertTrue(os.path.isfile(again))
        calls = []
        real = media.make_video
        media.make_video = lambda *a, **k: calls.append(1) or real(*a, **k)
        try:
            convert_everything()
        finally:
            media.make_video = real
        # The fixture is generated the same way, so it is the same content.
        self.assertEqual(calls, [], "same content: its copies already exist")
        self.assertFalse(os.path.exists(again))
        self.assertTrue(os.path.exists(again + config.STUB))
        self.assertEqual([n for n in {library.item(i, True)["name"] for i in ids("visible")} if n == "IMG_8002.mp4"],
                         ["IMG_8002.mp4"], "one item, not two")

    def test_7_copies_missing_and_file_gone_is_reported_not_hidden(self):
        victim = item_named("IMG_8003.HEIC")
        shutil.rmtree(media.deriv_dir(victim["key"]))
        con = library.connect()
        with con:
            con.execute("UPDATE items SET status='new' WHERE id=?", (victim["id"],))
        convert_everything()
        failed = {f["rel_path"]: f["error"] for f in library.failures()}
        self.assertIn("Import it again", failed.get("Visible/Trip/IMG_8003.HEIC", ""))

    def _fresh(self, name, label):
        """One more converted photo in a folder of its own: its bytes, where it
        was, and its key."""
        path = fixtures.photo(os.path.join(config.MEDIA_DIR, "Visible", "Cut", name), 1200, 900, label)
        with open(path, "rb") as f:
            data = f.read()
        convert_everything()
        self.assertFalse(os.path.exists(path))
        return data, path, item_named(name)["key"]

    def test_8_copies_are_on_the_disk_before_the_full_size_file_goes(self):
        # What a program writes is not on the disk for some seconds. Removing
        # the full-size file inside those seconds, with a power cut inside them
        # too, would leave a stand-in and nothing behind it.
        folder = os.path.join(config.MEDIA_DIR, "Visible", "Durable")
        fixtures.photo(os.path.join(folder, "IMG_8020.jpg"), 1200, 900, "durable")
        order, real_disk, real_remove = [], library._to_disk, os.remove
        library._to_disk = lambda p: (order.append(("disk", os.path.basename(p))), real_disk(p))[1]
        os.remove = lambda p, *a, **k: (order.append(("remove", os.path.basename(p))), real_remove(p, *a, **k))[1]
        try:
            convert_everything()
        finally:
            library._to_disk, os.remove = real_disk, real_remove
        gone = order.index(("remove", "IMG_8020.jpg"))
        before = {name for what, name in order[:gone] if what == "disk"}
        self.assertLessEqual({"t.webp", "m.webp", "l.webp", "done.json", "Durable"}, before,
                             "every copy, their record and the stand-in's name, before the file is removed")

    def test_9a_a_copy_damaged_behind_a_good_record_is_found_and_mended_by_importing_again(self):
        # The record of the copies is written last and is tiny, so it can
        # survive a power cut that a copy did not. Nothing used to look again.
        data, path, key = self._fresh("IMG_8030.jpg", "cut")
        self.assertEqual(library.verify()["damaged"], 0)
        with open(os.path.join(media.deriv_dir(key), "m.webp"), "wb"):
            pass                                            # as the power cut left it
        found = library.verify()
        self.assertEqual(found["damaged"], 1)
        self.assertGreaterEqual(found["items"], 3)
        convert_everything()
        failed = {f["rel_path"]: f["error"] for f in library.failures()}
        self.assertIn("Import it again", failed.get("Visible/Cut/IMG_8030.jpg", ""),
                      "the full-size file has gone, so it says so instead of showing a broken picture")
        self.assertNotIn("IMG_8030.jpg", {library.item(i, True)["name"] for i in ids("visible")})
        with open(path, "wb") as f:                         # copied in again, same place
            f.write(data)
        convert_everything()
        self.assertEqual(item_named("IMG_8030.jpg")["key"], key)
        self.assertGreater(os.path.getsize(os.path.join(media.deriv_dir(key), "m.webp")), 0, "made again")
        self.assertFalse(os.path.exists(path), "and the full-size file removed again, not left beside its stand-in")
        self.assertEqual(library.verify()["damaged"], 0)

    def test_9b_an_index_behind_the_folders_reads_the_key_from_the_stand_in(self):
        # The index is the last thing to reach the disk. After a power cut it
        # can say "not converted yet" of an item whose copies are whole.
        data, path, key = self._fresh("IMG_8031.jpg", "behind")
        con = library.connect()
        with con:
            con.execute("UPDATE items SET status='new', key=NULL, trashed=0, info=NULL WHERE name='IMG_8031.jpg'")
        calls, real = [], media.make_photo
        media.make_photo = lambda *a, **k: calls.append(1) or real(*a, **k)
        try:
            convert_everything()
        finally:
            media.make_photo = real
        self.assertEqual(calls, [], "nothing needed making")
        self.assertEqual(item_named("IMG_8031.jpg")["key"], key)
        self.assertTrue(item_named("IMG_8031.jpg")["trashed"])

    def test_9c_what_is_in_the_folders_without_being_an_item_is_counted(self):
        folder = os.path.join(config.MEDIA_DIR, "Visible", "Cut")
        before = library.scan()
        open(os.path.join(folder, "IMG_8040.jpg"), "wb").close()            # a name with nothing in it
        stopped = os.path.join(folder, ".IMG_8041.jpg.part-0a1b2c3d")
        with open(stopped, "wb") as f:
            f.write(b"half")                                                # stopped half-way in
        os.utime(stopped, (time.time() - 1200, time.time() - 1200))         # twenty minutes ago
        with open(os.path.join(folder, ".IMG_8042.jpg.part-0a1b2c3d"), "wb") as f:
            f.write(b"half")                                                # still on its way in
        with open(os.path.join(folder, "notes.txt"), "w") as f:
            f.write("not a picture")
        after = library.scan()
        self.assertEqual([after[k] - before[k] for k in ("empty", "partial", "other", "total")], [1, 1, 1, 0],
                         "one that is still arriving is not counted as left behind")
        # And the admin page is told which, so that nobody has to go looking.
        named = {(f["path"], f["why"]) for f in after["left"]}
        self.assertLessEqual({("Visible/Cut/IMG_8040.jpg", "empty"), ("Visible/Cut/IMG_8041.jpg", "partial"),
                              ("Visible/Cut/notes.txt", "other")}, named)
        self.assertNotIn(("Visible/Cut/IMG_8042.jpg", "partial"), named)
        for name in ("IMG_8040.jpg", ".IMG_8041.jpg.part-0a1b2c3d", ".IMG_8042.jpg.part-0a1b2c3d", "notes.txt"):
            os.remove(os.path.join(folder, name))

    def test_9e_a_long_conversion_does_not_hold_up_a_look_at_the_folders_or_outlive_its_file(self):
        # Seen on a NAS: everything was deleted through the import door, and
        # the wall went on showing it, because the look that would have noticed
        # waited for the video being converted, which had hours to go.
        from waterfall.worker import Worker
        w = Worker()
        w._check = False
        w._wake.set()
        w._tick()
        data, path, key = self._fresh("IMG_8050.jpg", "meanwhile")
        stand_in = path + config.STUB
        still_here = os.path.join(config.MEDIA_DIR, "Visible", "Trip", "IMG_8002.mp4" + config.STUB)
        os.remove(stand_in)                                 # deleted through the door, mid-conversion
        w.rescan_now()                                      # which asks for a look
        w._meanwhile(still_here)                            # ... and the conversion's next second gives it one
        self.assertIsNotNone(w.state["last_scan_at"])
        self.assertIsNone(library.connect().execute("SELECT 1 FROM items WHERE name='IMG_8050.jpg'").fetchone(),
                          "gone from the wall without waiting for the video to finish")
        # The file being converted is itself removed: the work is stopped, and a look is asked for.
        with self.assertRaises(media.MediaError):
            w._meanwhile(os.path.join(config.MEDIA_DIR, "Visible", "Trip", "no-longer-here.mov"))
        self.assertIsNone(w.state["last_scan_at"])
        library.close()

    def test_9f_what_an_abandoned_upload_left_is_cleared_as_it_starts(self):
        # The daily sweep never came on a machine restarted more often than daily.
        from waterfall.worker import Worker
        folder = os.path.join(config.MEDIA_DIR, "Visible", "Cut")
        old = os.path.join(folder, ".IMG_8060.jpg.part-0a1b2c3d")
        with open(old, "wb") as f:
            f.write(b"half")
        os.utime(old, (time.time() - 2 * 86400, time.time() - 2 * 86400))
        w = Worker()
        w._check = False
        w._wake.set()
        w._tick()
        self.assertFalse(os.path.exists(old))
        self.assertEqual(w.state["last_scan"]["partial"], 0)
        library.close()

    def test_9d_the_converter_checks_at_its_start_and_when_the_admin_asks(self):
        from waterfall.worker import Worker
        w = Worker()

        def tick():
            w._wake.set()                   # so that an idle converter returns instead of waiting
            w._tick()

        tick()
        self.assertEqual(w.state["checked"]["damaged"], 0, "checked once, as it starts")
        data, path, key = self._fresh("IMG_8032.jpg", "asked")
        os.truncate(os.path.join(media.deriv_dir(key), "l.webp"), 5)
        first = w.state["checked"]["at"]
        w.rescan_now()                      # the look an upload or the door asks for
        tick()
        self.assertEqual(w.state["checked"]["at"], first, "an ordinary look does not check every copy")
        w.rescan_now(check=True)            # the button on the admin page
        tick()
        self.assertEqual(w.state["checked"]["damaged"], 1)
        for _ in range(library.MAX_ATTEMPTS):
            tick()
        self.assertIn("Visible/Cut/IMG_8032.jpg", {f["rel_path"] for f in library.failures()})
        library.close()


class TestPlaceAlbums(unittest.TestCase):
    """An album by town: everything on one wall named for the same town, from
    any folder and any year. The town is worked out once per item, in the
    background, and kept in the index; the album and the item's own (i) read
    the same name, so the album is exactly the items that name it."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="waterfall-places-")
        point_at(os.path.join(self.dir, "data"), os.path.join(self.dir, "data", "media"))
        auth.set_passwords(ADMIN, None)
        v, h = os.path.join(config.MEDIA_DIR, "Visible"), os.path.join(config.MEDIA_DIR, "Hidden")
        f = fixtures
        f.photo(os.path.join(v, "Trips", "IMG_8001.jpg"), 900, 600, "O1", when="2024:06:01 10:00:00", gps=(59.913, 10.739))
        f.photo(os.path.join(v, "Trips", "IMG_8002.jpg"), 900, 600, "O2", when="2019:06:01 10:00:00", gps=(59.921, 10.752))
        f.photo(os.path.join(v, "Home", "IMG_8003.jpg"), 900, 600, "O3", when="2021:01:01 10:00:00", gps=(59.915, 10.745))
        f.photo(os.path.join(v, "Trips", "IMG_8004.jpg"), 900, 600, "B1", when="2024:06:05 10:00:00", gps=(60.392, 5.324))
        f.photo(os.path.join(v, "Trips", "IMG_8005.jpg"), 900, 600, "none", when="2024:06:06 10:00:00")
        f.photo(os.path.join(h, "Secret", "IMG_8006.jpg"), 900, 600, "S1", when="2024:06:07 10:00:00", gps=(59.914, 10.741))
        convert_everything()
        self.oslo, self.bergen = places.nearest(59.913, 10.739), places.nearest(60.392, 5.324)

    def tearDown(self):
        point_at(DATA)
        shutil.rmtree(self.dir, ignore_errors=True)

    def name_all(self):
        rounds = 0
        while library.sync_places(limit=2):          # a small batch, so the batching is tested too
            rounds += 1
        return rounds

    def album(self, realm, place, kind="all"):
        return sorted(library.item(i["id"], allow_hidden=True)["name"]
                      for i in library.feed(realm, None, "new", 1, 0, 100, kind, None, place))

    def test_an_album_is_every_item_named_for_the_same_town_on_one_wall(self):
        self.assertTrue(self.oslo and self.bergen and self.oslo != self.bergen, (self.oslo, self.bergen))
        self.assertEqual(self.album("visible", self.oslo), [], "not named yet: nothing claims to be there")
        self.assertEqual(self.name_all(), 3, "six items, two at a time")
        self.assertEqual(self.album("visible", self.oslo), ["IMG_8001.jpg", "IMG_8002.jpg", "IMG_8003.jpg"],
                         "both folders, years apart")
        self.assertEqual(self.album("visible", self.bergen), ["IMG_8004.jpg"])
        self.assertEqual(self.album("hidden", self.oslo), ["IMG_8006.jpg"], "the Hidden wall's own, and only it")
        self.assertEqual(library.place_totals("visible", self.oslo), {"photos": 3, "videos": 0})
        self.assertEqual(library.place_totals("hidden", self.oslo), {"photos": 1, "videos": 0})
        self.assertEqual(self.album("visible", self.oslo, "video"), [])
        # The (i) names the album the item is in; one with no position, none.
        for name in ("IMG_8001.jpg", "IMG_8003.jpg"):
            self.assertEqual(item_named(name)["place"], self.oslo)
        self.assertIsNone(item_named("IMG_8005.jpg").get("place"))
        self.assertNotIn("IMG_8005.jpg", self.album("visible", self.oslo) + self.album("visible", self.bergen))

    def test_the_wall_is_part_of_the_question_over_http(self):
        self.name_all()
        from waterfall.app import app
        visitor = app.test_client()
        r = visitor.get("/api/feed?" + urllib.parse.urlencode({"realm": "hidden", "place": self.oslo}))
        self.assertEqual(r.status_code, 403, "the Hidden wall's album is the admin's")
        got = visitor.get("/api/feed?" + urllib.parse.urlencode({"place": self.oslo})).get_json()
        self.assertEqual(len(got["items"]), 3)
        self.assertEqual(got["totals"], {"photos": 3, "videos": 0})
        hidden_id = library.connect().execute("SELECT id FROM items WHERE name='IMG_8006.jpg'").fetchone()["id"]
        self.assertNotIn(hidden_id, [i["id"] for i in got["items"]])
        later = visitor.get("/api/feed?" + urllib.parse.urlencode({"place": self.oslo, "offset": 1})).get_json()
        self.assertNotIn("totals", later, "counted once, with the first page")
        self.assertNotIn("totals", visitor.get("/api/feed").get_json(), "nor for any other wall")
        admin = app.test_client()
        admin.post("/api/login", json={"password": ADMIN}, headers={"X-Waterfall": "1"})
        got = admin.get("/api/feed?" + urllib.parse.urlencode({"realm": "hidden", "place": self.oslo})).get_json()
        self.assertEqual([i["id"] for i in got["items"]], [hidden_id])
        one = visitor.get(f"/api/item/{got['items'][0]['id']}")
        self.assertEqual(one.status_code, 404, "and the item itself stays the admin's")

    def test_a_new_list_of_places_names_everything_again(self):
        self.name_all()
        self.assertEqual(library.sync_places(), 0, "named once")
        stamps = {r[0] for r in library.connect().execute("SELECT place_v FROM items WHERE status='ready'")}
        self.assertEqual(stamps, {library.place_stamp()})
        self.assertTrue(library.place_stamp().startswith(places.fingerprint() + "."))
        # A village added by hand, or a rebuilt list: everything is named again.
        was = places._fingerprint
        try:
            places._fingerprint = "another list"
            self.assertIsNotNone(item_named("IMG_8001.jpg")["place"], "until then, worked out on the spot")
            self.assertEqual(library.sync_places(limit=100), 6)
            self.assertEqual(library.sync_places(), 0)
        finally:
            places._fingerprint = was
        self.name_all()
        # The (i) reads the name kept for the album, not one worked out afresh.
        con = library.connect()
        with con:
            con.execute("UPDATE items SET place='Elsewhere, Norway' WHERE name='IMG_8001.jpg'")
        self.assertEqual(item_named("IMG_8001.jpg")["place"], "Elsewhere, Norway")
        self.assertEqual(self.album("visible", "Elsewhere, Norway"), ["IMG_8001.jpg"])
        # Converted afresh (new content), an item is named again.
        self.assertIn("trashed=?, place_v=NULL WHERE id=?", inspect.getsource(library.convert))
        # ...and an item changed while it was being named is left for the next round.
        with con:
            con.execute("UPDATE items SET place_v=NULL")
        real = library.places.nearest
        def meanwhile(lat, lon):
            with library.connect():
                library.connect().execute("UPDATE items SET info=info || ' ' WHERE name='IMG_8002.jpg'")
            return real(lat, lon)
        try:
            library.places.nearest = meanwhile
            library.sync_places(limit=100)
        finally:
            library.places.nearest = real
        row = con.execute("SELECT place_v FROM items WHERE name='IMG_8002.jpg'").fetchone()
        self.assertIsNone(row["place_v"])
        self.assertEqual(library.sync_places(limit=100), 1)

    def test_the_converter_names_towns_between_conversions(self):
        from waterfall import worker
        tick = inspect.getsource(worker.Worker._tick)
        self.assertLess(tick.index("named = library.sync_places()"), tick.index("todo = library.pending()"))
        self.assertIn("if named:\n                return", tick, "and goes round again at once while idle")


class FakeMapServer:
    """A stand-in for the map server the relay is set up with: it answers what
    it is told to, and keeps every request it was sent, headers and all."""

    def __init__(self):
        self.asked: list = []
        self.answers: dict = {}           # path -> (status, headers, body)
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.asked.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                path = urllib.parse.unquote(self.path.split("?")[0])
                status, headers, body = outer.answers.get(path, (404, {}, b"not here"))
                if headers.get("ETag") and self.headers.get("If-None-Match") == headers["ETag"]:
                    status, body = 304, b""
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def nobody_listening() -> str:
    """An address on this machine where nothing answers."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


class TestMap(unittest.TestCase):
    """The map (README.md, "The map"): where the photos on a wall were taken.
    Positions are kept in the index with the towns; the map's points are what
    the wall shows and never the other wall's; the photos under one marker
    open through the feed, which answers only for the wall asked for; and the
    map itself is relayed from the map server set up, a few known paths, with
    nothing of the visitor's passed on."""

    NAMES = ("IMG_8001.jpg", "IMG_8002.jpg", "IMG_8003.jpg", "IMG_8004.jpg", "IMG_8005.jpg", "IMG_8006.jpg")

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="waterfall-map-")
        point_at(os.path.join(cls.dir, "data"), os.path.join(cls.dir, "data", "media"))
        auth.set_passwords(ADMIN, None, clear_viewer=True)
        v, h = os.path.join(config.MEDIA_DIR, "Visible"), os.path.join(config.MEDIA_DIR, "Hidden")
        f = fixtures
        f.photo(os.path.join(v, "Trips", "IMG_8001.jpg"), 900, 600, "O1", when="2024:06:01 10:00:00", gps=(59.913, 10.739))
        f.photo(os.path.join(v, "Trips", "IMG_8002.jpg"), 900, 600, "O2", when="2019:06:01 10:00:00", gps=(59.921, 10.752))
        f.photo(os.path.join(v, "Home", "IMG_8003.jpg"), 900, 600, "O3", when="2021:01:01 10:00:00", gps=(59.915, 10.745))
        f.photo(os.path.join(v, "Trips", "IMG_8004.jpg"), 900, 600, "B1", when="2024:06:05 10:00:00", gps=(60.392, 5.324))
        f.photo(os.path.join(v, "Trips", "IMG_8005.jpg"), 900, 600, "none", when="2024:06:06 10:00:00")
        f.photo(os.path.join(h, "Secret", "IMG_8006.jpg"), 900, 600, "S1", when="2024:06:07 10:00:00", gps=(59.914, 10.741))
        convert_everything()
        while library.sync_places(limit=50):
            pass
        cls.id = {name: item_named(name)["id"] for name in cls.NAMES}
        cls.oslo = places.nearest(59.913, 10.739)

    @classmethod
    def tearDownClass(cls):
        point_at(DATA)
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        from waterfall import app as web
        self.web = web
        web._map_down["until"] = 0.0
        web._map_seen.update(at=0.0, value=None)
        auth.set_passwords(ADMIN, None, clear_viewer=True)

    def client(self, password: str | None = None):
        c = self.web.app.test_client()
        if password:
            r = c.post("/api/login", json={"password": password}, headers={"X-Waterfall": "1"})
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return c

    def names(self, ids_: list) -> list:
        by_id = {v: k for k, v in self.id.items()}
        return [by_id[i] for i in ids_]

    # ------------------------------------------------------------ positions --
    def test_positions_are_kept_in_the_index_with_the_towns(self):
        con = library.connect()
        row = con.execute("SELECT lat, lon FROM items WHERE name='IMG_8001.jpg'").fetchone()
        self.assertAlmostEqual(row["lat"], 59.913, places=3)
        self.assertAlmostEqual(row["lon"], 10.739, places=3)
        self.assertIsNone(con.execute("SELECT lat FROM items WHERE name='IMG_8005.jpg'").fetchone()["lat"],
                          "no position, none kept")
        got = library.map_points("visible")
        self.assertEqual(self.names([p[0] for p in got["points"]]),
                         ["IMG_8002.jpg", "IMG_8003.jpg", "IMG_8001.jpg", "IMG_8004.jpg"],
                         "oldest first, so that the last of a stack is its newest")
        first = got["points"][0]
        self.assertEqual(len(first), 5, "id, latitude, longitude, kind, key: nothing else")
        self.assertEqual(first[3], "p")
        self.assertRegex(first[4], r"^[0-9a-f]{24}$")
        self.assertEqual(first[1], round(first[1], 5))
        self.assertEqual(got["reading"], 0)

    def test_an_index_from_before_the_map_has_every_position_read_once(self):
        con = library.connect()
        try:
            with con:     # as 0.8.3 left it: towns named, no positions, the old stamp
                con.execute("UPDATE items SET place_v=?, lat=NULL, lon=NULL", (places.fingerprint(),))
            got = library.map_points("visible")
            self.assertEqual((got["points"], got["reading"]), ([], 5), "says how many are still to be read")
            while library.sync_places(limit=2):
                pass
            self.assertEqual(len(library.map_points("visible")["points"]), 4)
            self.assertEqual(library.map_points("visible")["reading"], 0)
        finally:
            while library.sync_places(limit=50):
                pass

    def test_the_map_shows_what_the_wall_shows(self):
        visible, hidden = section_ids("visible"), section_ids("hidden")
        def on_map(realm, **kw):
            return self.names([p[0] for p in library.map_points(realm, **kw)["points"]])
        self.assertEqual(on_map("visible", section_id=visible["Trips"]), ["IMG_8002.jpg", "IMG_8001.jpg", "IMG_8004.jpg"])
        self.assertEqual(on_map("visible", place=self.oslo), ["IMG_8002.jpg", "IMG_8003.jpg", "IMG_8001.jpg"])
        self.assertEqual(on_map("visible", kind="video"), [])
        self.assertEqual(len(on_map("visible", kind="photo")), 4)
        self.assertEqual(on_map("visible", section_id=hidden["Secret"]), [], "the other wall's section: nothing")
        self.assertEqual(on_map("hidden"), ["IMG_8006.jpg"])
        self.assertEqual(on_map("hidden", place=self.oslo), ["IMG_8006.jpg"], "the same town, its own wall only")
        try:      # a tag cannot pull an item across either
            library.set_tag(self.id["IMG_8004.jpg"], "Favourites", True)
            library.set_tag(self.id["IMG_8006.jpg"], "Favourites", True)
            self.assertEqual(on_map("visible", tag="Favourites"), ["IMG_8004.jpg"])
            self.assertEqual(on_map("hidden", tag="Favourites"), ["IMG_8006.jpg"])
        finally:
            library.set_tag(self.id["IMG_8004.jpg"], "Favourites", False)
            library.set_tag(self.id["IMG_8006.jpg"], "Favourites", False)

    # ----------------------------------------------------------------- http --
    def test_the_hidden_walls_map_is_the_admins_alone(self):
        with mock.patch.object(config, "MAP_URL", "http://127.0.0.1:9"):
            visitor = self.client()
            self.assertEqual(visitor.get("/api/map?realm=hidden").status_code, 403)
            r = visitor.get("/api/map")
            self.assertEqual(r.headers["Cache-Control"], "no-store", "never kept on the device")
            points = [p[0] for p in r.get_json()["points"]]
            self.assertEqual(len(points), 4)
            self.assertNotIn(self.id["IMG_8006.jpg"], points)
            secret = section_ids("hidden")["Secret"]
            self.assertEqual(visitor.get(f"/api/map?section={secret}").get_json()["points"], [])
            admin = self.client(ADMIN)
            hidden = admin.get("/api/map?realm=hidden").get_json()["points"]
            self.assertEqual([p[0] for p in hidden], [self.id["IMG_8006.jpg"]])
            # For the admin, the Hidden wall's map is the Visible one's in every way.
            self.assertEqual(admin.get("/api/map").get_json(), r.get_json())
            self.assertEqual(len(hidden[0]), 5)
            try:
                auth.set_passwords(ADMIN, VIEWER)
                self.assertEqual(self.client().get("/api/map").status_code, 401)
            finally:
                auth.set_passwords(ADMIN, None, clear_viewer=True)

    def test_an_album_from_the_map_holds_only_its_own_walls_items(self):
        every = ",".join(str(i) for i in self.id.values())
        visitor = self.client()
        got = visitor.get(f"/api/feed?ids={every}&order=new").get_json()
        self.assertEqual(self.names([i["id"] for i in got["items"]]),
                         ["IMG_8005.jpg", "IMG_8004.jpg", "IMG_8001.jpg", "IMG_8003.jpg", "IMG_8002.jpg"],
                         "the Visible wall's, newest first, and never the Hidden one")
        self.assertNotIn("totals", got, "the page knows how many it asked for")
        old = visitor.get(f"/api/feed?ids={every}&order=old").get_json()["items"]
        self.assertEqual(self.names([i["id"] for i in old])[0], "IMG_8002.jpg")
        only = visitor.get(f"/api/feed?ids={self.id['IMG_8006.jpg']}").get_json()["items"]
        self.assertEqual(only, [], "a Hidden item asked for by number, on the Visible wall")
        self.assertEqual(visitor.get(f"/api/feed?realm=hidden&ids={every}").status_code, 403)
        admin = self.client(ADMIN)
        got = admin.get(f"/api/feed?realm=hidden&ids={every}").get_json()["items"]
        self.assertEqual(self.names([i["id"] for i in got]), ["IMG_8006.jpg"], "and the other way round")
        self.assertEqual(visitor.get("/api/feed?ids=12,x").status_code, 400)
        self.assertEqual(visitor.get("/api/feed?ids=").get_json()["items"], [])
        many = ",".join(str(n) for n in range(1, 2000))
        self.assertEqual(len(visitor.get(f"/api/feed?ids={many}&limit=100").get_json()["items"]), 5,
                         "a list too long is cut, never refused")
        section = section_ids("visible")["Home"]
        by_number = visitor.get(f"/api/feed?ids={self.id['IMG_8001.jpg']}&section={section}").get_json()["items"]
        self.assertEqual(self.names([i["id"] for i in by_number]), ["IMG_8001.jpg"], "the numbers decide, not the section")

    def test_without_a_map_set_up_there_is_none_anywhere(self):
        with mock.patch.object(config, "MAP_URL", ""):
            c = self.client()
            self.assertFalse(c.get("/api/me").get_json()["map"])
            self.assertEqual(c.get("/api/map").status_code, 404)
            self.assertEqual(c.get("/map/styles/dark.json").status_code, 404)
            self.assertIsNone(self.client(ADMIN).get("/api/admin/status").get_json()["map"])
        with mock.patch.object(config, "MAP_URL", "http://127.0.0.1:9"):
            self.assertTrue(self.client().get("/api/me").get_json()["map"])
        for value, expected in (("http://10.0.0.5:8100/", "http://10.0.0.5:8100"), ("ftp://x", ""),
                                ("not an address", ""), ("", ""), ("https://maps.example ", "https://maps.example")):
            self.assertEqual(config._map_url(value), expected, value)

    def test_the_relay_passes_on_map_paths_only_and_nothing_of_the_visitor(self):
        fake = FakeMapServer()
        self.addCleanup(fake.close)
        tile = gzip.compress(b"\x1a\x02tile")
        fake.answers = {
            "/styles/dark.json": (200, {"Content-Type": "application/json", "ETag": '"s1"',
                                        "Cache-Control": "public, max-age=86400"}, b'{"version": 8}'),
            "/tiles/osm/3/4/2.mvt": (200, {"Content-Type": "application/vnd.mapbox-vector-tile",
                                           "Content-Encoding": "gzip", "X-Secret": "kept back",
                                           "Cache-Control": "public, max-age=31536000, immutable"}, tile),
            "/tiles/osm/3/4/3.mvt": (204, {}, b""),
            "/fonts/Noto Sans Regular,Noto Sans Medium/0-255.pbf": (200, {"Content-Type": "application/x-protobuf"}, b"glyphs"),
        }
        with mock.patch.object(config, "MAP_URL", fake.url):
            c = self.client(ADMIN)                       # a visitor with a sign-in cookie
            r = c.get("/map/styles/dark.json", headers={"Accept-Encoding": "identity"})
            self.assertEqual((r.status_code, r.get_data()), (200, b'{"version": 8}'))
            self.assertEqual(r.headers["Cache-Control"], "public, max-age=86400")
            path, headers = fake.asked[-1]
            self.assertEqual(path, "/styles/dark.json")
            self.assertNotIn("cookie", headers, "the visitor's sign-in stays here")
            self.assertNotIn("authorization", headers)
            self.assertEqual(headers["x-forwarded-prefix"], "/map", "so the style's addresses come back here")
            self.assertEqual(headers["x-forwarded-proto"], "http")
            self.assertEqual(headers["x-forwarded-host"], "localhost")
            # A tile: its version passed on and nothing else; gzip kept for a browser that takes it.
            r = c.get("/map/tiles/osm/3/4/2.mvt?v=20261218&who=me", headers={"Accept-Encoding": "gzip"})
            self.assertEqual(fake.asked[-1][0], "/tiles/osm/3/4/2.mvt?v=20261218")
            self.assertEqual((r.headers["Content-Encoding"], r.get_data()), ("gzip", tile))
            self.assertNotIn("X-Secret", r.headers, "only the headers a map needs come back")
            r = c.get("/map/tiles/osm/3/4/2.mvt?v=nonsense")
            self.assertEqual(fake.asked[-1][0], "/tiles/osm/3/4/2.mvt")
            self.assertEqual(r.get_data(), gzip.decompress(tile), "unpacked for one that does not")
            self.assertNotIn("Content-Encoding", r.headers)
            self.assertEqual(c.get("/map/tiles/osm/3/4/3.mvt").status_code, 204, "an empty tile stays empty")
            self.assertEqual(r.headers["Content-Type"], "application/vnd.mapbox-vector-tile")
            # What each address is, Waterfall says itself: a map server that sends a
            # page, or packing nobody asked for, is not passed on as one.
            fake.answers["/styles/light.json"] = (200, {"Content-Type": "text/html"}, b"<script>alert(1)</script>")
            r = c.get("/map/styles/light.json")
            self.assertEqual((r.status_code, r.mimetype), (200, "application/json"))
            self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
            self.assertNotIn("Content-Security-Policy", r.headers, "never treated as a page")
            fake.answers["/sprites/dark.png"] = (200, {"Content-Type": "image/png", "Content-Encoding": "br"}, b"x")
            self.assertEqual(c.get("/map/sprites/dark.png").status_code, 502)
            fake.answers["/sprites/dark.json"] = (200, {"Content-Encoding": "gzip"}, b"not gzip at all")
            self.assertEqual(c.get("/map/sprites/dark.json").status_code, 502)
            self.assertEqual(c.get("/map/fonts/Noto Sans Regular,Noto Sans Medium/0-255.pbf").get_data(), b"glyphs")
            self.assertEqual(c.get("/map/fonts/Noto Sans Bold/0-255.pbf").status_code, 404, "not on the map: 404")
            # Revalidation goes through.
            r = c.get("/map/styles/dark.json", headers={"If-None-Match": '"s1"'})
            self.assertEqual(r.status_code, 304)
            # Nothing but the map's own paths, and nothing but reading them.
            asked = len(fake.asked)
            for path in ("/map/healthz", "/map/lib/maplibre-gl-6.22.0/maplibre-gl.mjs", "/map/areas.geojson",
                         "/map/tiles/osm/1/2/3.png", "/map/styles/white.json", "/map/", "/map/sprites/x.png",
                         "/map/fonts/..%2F..%2Fetc/0-255.pbf", "/map/tiles/osm/1/2/3.mvt/extra"):
                self.assertEqual(c.get(path).status_code, 404, path)
            self.assertEqual(c.post("/map/styles/dark.json", headers={"X-Waterfall": "1"}).status_code, 405)
            self.assertEqual(len(fake.asked), asked, "none of those reached the map server")
            try:
                auth.set_passwords(ADMIN, VIEWER)
                self.assertEqual(self.client().get("/map/styles/dark.json").status_code, 401,
                                 "behind the same password as the wall")
            finally:
                auth.set_passwords(ADMIN, None, clear_viewer=True)
            self.assertEqual(len(fake.asked), asked)

    def test_a_map_server_that_is_off_costs_one_wait(self):
        with mock.patch.object(config, "MAP_URL", nobody_listening()):
            c = self.client()
            self.assertEqual(c.get("/map/styles/dark.json").status_code, 502)
            self.assertGreater(self.web._map_down["until"], time.time(), "and the relay rests")
            started = time.monotonic()
            self.assertEqual(c.get("/map/tiles/osm/1/1/1.mvt").status_code, 502)
            self.assertLess(time.monotonic() - started, 1, "said at once, not after another wait")

    def test_the_admin_sees_whether_the_map_answers(self):
        fake = FakeMapServer()
        self.addCleanup(fake.close)
        fake.answers = {"/healthz": (200, {"Content-Type": "application/json"},
                                     b'{"ok": true, "build": "20261218", "error": null}')}
        admin = self.client(ADMIN)
        with mock.patch.object(config, "MAP_URL", fake.url):
            got = admin.get("/api/admin/status").get_json()["map"]
            self.assertEqual((got["ok"], got["build"], got["address"]), (True, "20261218", fake.url))
            fake.answers = {}
            self.assertTrue(admin.get("/api/admin/status").get_json()["map"]["ok"], "asked at most once a minute")
            self.web._map_seen.update(at=0.0)
            got = admin.get("/api/admin/status").get_json()["map"]
            self.assertFalse(got["ok"])
            self.assertIn("404", got["error"])
        with mock.patch.object(config, "MAP_URL", nobody_listening()):
            self.web._map_seen.update(at=0.0, value=None)
            got = admin.get("/api/admin/status").get_json()["map"]
            self.assertFalse(got["ok"])
            self.assertIn("not reachable", got["error"])
        self.assertEqual(self.client().get("/api/admin/status").status_code, 403, "the admin's alone")

    # ------------------------------------------------------------- the page --
    def test_the_page_may_draw_the_map_and_still_nothing_from_elsewhere(self):
        r = self.client().get("/")
        policy = r.headers["Content-Security-Policy"]
        self.assertIn("img-src 'self' data: blob:", policy, "MapLibre draws its symbols from blob: images")
        self.assertNotRegex(policy, r"https?:|\*", "no other site, ever")
        page = r.get_data(as_text=True)
        self.assertRegex(page, r'<button id="open-map"[^>]*\bhidden\b', "hidden until the server says there is a map")
        self.assertIn('id="map-view" hidden', page)
        js = self.client().get("/static/app.js").get_data(as_text=True)
        self.assertNotIn("maps.apple.com", js)
        self.assertNotRegex(js, r"https?://", "no address anywhere else")
        section = js[js.index("// ------------------------------------------------------------------ map --"):
                     js.index("// ------------------------------------------------- settings and admin --")]
        for never in ("localStorage", "sessionStorage", "hash:", "indexedDB", "caches."):
            self.assertNotIn(never, section, f"nothing of the map is kept on the device ({never})")
        self.assertIn("style: '/map/styles/dark.json'", section)
        self.assertIn("const MAP_LIB = '/static/vendor/maplibre/';", section)
        self.assertIn("api('/api/map?' + wallQuery())", section, "the wall's own question")
        # Whatever changes or takes away the wall closes the map first.
        for name in ("function setSection(", "async function setTag(", "function setCity(", "function showGate("):
            body = js[js.index(name):]
            body = body[:body.index("\n  }\n")]
            self.assertIn("closeMap();", body, name)
        realm = js[js.index("async function setRealm("):]
        realm = realm[:realm.index("\n  }\n")]
        self.assertLess(realm.index("closeMap('wall')"), realm.index("keepPlace()"))
        self.assertIn("if (!$('sheet').hidden) return closeSheet();\n    if (state.viewing) return closeViewer();\n    closeMap('all');", js,
                      "Back: the sheet, then the viewer, then the map")

    def test_the_map_library_is_maplibre_as_released(self):
        folder = os.path.join(os.path.dirname(os.path.abspath(library.__file__)), "static", "vendor", "maplibre")
        expected = {   # MapLibre GL JS 6.22.0, from the npm package checked against its published sha512
            "LICENSE.txt": "ee5fc05a0677eaf69601d2c7db0d9ecd6cc27c3abc1d0733bc9ed34707cf8ef2",
            "maplibre-gl-worker.mjs": "14531afed0d916ee11ae33d6be255a0ed815e705f4215cf7bf742c871290f850",
            "maplibre-gl.css": "6ab12996c35314b14b2d5fdb0a151bc40c20a94a3b8ef02128c8e82202ce6cf2",
            "maplibre-gl.mjs": "69aabd76b8f12c0ea23ad7baa1aa2450bf03779260c27cec184c17db25468dbc",
        }
        self.assertEqual(sorted(os.listdir(folder)), sorted(expected))
        for name, digest in expected.items():
            with open(os.path.join(folder, name), "rb") as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), digest, name)
        c = self.client()
        for name in ("maplibre-gl.mjs", "maplibre-gl-worker.mjs"):
            r = c.get(f"/static/vendor/maplibre/{name}")
            self.assertEqual(r.status_code, 200)
            self.assertIn(r.mimetype, ("text/javascript", "application/javascript"),
                          "a module is refused under any other type")
            r.close()
        # A new copy of the library is a new build of the page, or a phone could
        # run one version's library with another's worker. Its date is only made
        # to look newer: inside the image the tests may not touch its files.
        before = self.web._asset_version()
        real = os.path.getmtime
        def newer(path):
            return real(path) + (1e6 if path.endswith(os.path.join("maplibre", "maplibre-gl.css")) else 0)
        with mock.patch("os.path.getmtime", newer):
            self.assertNotEqual(self.web._asset_version(), before)


class TestLivePhotos(unittest.TestCase):
    """A Live Photo is a still and a clip with the same name. The still is the
    item; the clip becomes its moving copy, whichever of the two arrives first."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="waterfall-live-")
        point_at(os.path.join(self.dir, "data"), os.path.join(self.dir, "data", "media"))
        config.KEEP_ORIGINALS = False
        self.folder = os.path.join(config.MEDIA_DIR, "Hidden", "Days")

    def tearDown(self):
        config.KEEP_ORIGINALS = True
        point_at(DATA)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_clip_that_arrives_before_its_still_waits_for_it(self):
        clip = fixtures.video(os.path.join(self.folder, "IMG_7001.MOV"), 640, 480, 2)
        # Something holds the still up (here: it is not a picture yet).
        still = os.path.join(self.folder, "IMG_7001.JPG")
        with open(still, "wb") as f:
            f.write(b"not arrived properly")
        convert_everything()
        row = library.connect().execute("SELECT status FROM items WHERE name='IMG_7001.MOV'").fetchone()
        self.assertEqual(row["status"], "paired")
        self.assertTrue(os.path.exists(clip), "a clip whose still is not ready is kept, not thrown away")
        self.assertEqual(ids("hidden"), [], "and it is not shown as a video in the meantime")
        # The still arrives properly. The clip is sent for and filed with it.
        os.remove(still)
        fixtures.photo(still, 1600, 1200, "late")
        library.retry_failed()
        convert_everything()
        found = item_named("IMG_7001.JPG")
        self.assertGreater(found["sizes"]["live"], 0)
        self.assertFalse(os.path.exists(clip))
        self.assertEqual(sorted(os.listdir(self.folder)), ["IMG_7001.JPG.waterfall.txt"])
        self.assertEqual(library.counts()["paired"], 0)

    def test_a_waiting_clip_is_sent_for_by_a_still_whose_name_only_begins_with_its_own(self):
        # Some exports name the still for the file it was made from:
        # IMG_7004.HEIC_compressed.JPEG beside IMG_7004.MOV. The clip finds
        # that still; the still has to find the clip the same way.
        clip = fixtures.video(os.path.join(self.folder, "IMG_7004.MOV"), 640, 480, 2)
        other = fixtures.video(os.path.join(self.folder, "IMG_700.MOV"), 640, 360, 3)
        still = os.path.join(self.folder, "IMG_7004.HEIC_compressed.JPEG")
        with open(still, "wb") as f:
            f.write(b"not arrived properly")
        convert_everything()
        status = lambda name: library.connect().execute(
            "SELECT status FROM items WHERE name=?", (name,)).fetchone()["status"]
        self.assertEqual(status("IMG_7004.MOV"), "paired")
        os.remove(still)
        fixtures.photo(still, 1600, 1200, "late")
        library.retry_failed()
        convert_everything()
        self.assertGreater(item_named("IMG_7004.HEIC_compressed.JPEG")["sizes"]["live"], 0)
        self.assertFalse(os.path.exists(clip))
        self.assertEqual(library.counts()["paired"], 0)
        # A clip whose name is merely shorter is not this still's, and is a video as before.
        self.assertFalse(os.path.exists(other))
        self.assertEqual(item_named("IMG_700.MOV")["kind"], "video")
        self.assertEqual(sorted(os.listdir(self.folder)),
                         ["IMG_700.MOV.waterfall.txt", "IMG_7004.HEIC_compressed.JPEG.waterfall.txt"])

    def test_a_longer_video_with_a_photos_name_is_a_video(self):
        fixtures.photo(os.path.join(self.folder, "IMG_7002.jpg"), 1600, 1200, "still")
        fixtures.video(os.path.join(self.folder, "IMG_7002.mp4"), 640, 360, 5)
        convert_everything()
        kinds = {library.item(i, True)["name"]: library.item(i, True)["kind"] for i in ids("hidden")}
        self.assertEqual(kinds, {"IMG_7002.jpg": "photo", "IMG_7002.mp4": "video"})
        self.assertNotIn("live", item_named("IMG_7002.jpg"))

    def test_the_clip_is_served_like_any_other_copy_and_hidden_with_its_photo(self):
        from waterfall.app import app
        fixtures.photo(os.path.join(self.folder, "IMG_7003.HEIC"), 1512, 2016, "hidden live")
        fixtures.video(os.path.join(self.folder, "IMG_7003.MOV"), 640, 480, 2)
        convert_everything()
        auth.set_passwords(ADMIN, None)
        key = item_named("IMG_7003.HEIC")["key"]
        url = f"/m/{PIPELINE}/{key}/live.mp4"
        self.assertEqual(app.test_client().get(url).status_code, 404, "a hidden photo's clip is hidden too")
        admin = app.test_client()
        admin.post("/api/login", json={"password": ADMIN}, headers={"X-Waterfall": "1"})
        whole = admin.get(url)
        self.assertEqual((whole.status_code, whole.mimetype), (200, "video/mp4"))
        self.assertIn("immutable", whole.headers["Cache-Control"])
        self.assertEqual(admin.get(url, headers={"Range": "bytes=0-9"}).status_code, 206)
        feed = admin.get("/api/feed?realm=hidden&order=new").get_json()["items"]
        self.assertEqual([i.get("lv") for i in feed], [1])
        self.assertTrue(library.copies_complete(key, library._load_done(key, "photo")))
        os.remove(os.path.join(media.deriv_dir(key), "live.mp4"))
        self.assertFalse(library.copies_complete(key, library._load_done(key, "photo")),
                         "a Live Photo whose clip has gone missing is not complete")


class TestKeyPhoto(unittest.TestCase):
    """A Live Photo can be shown by any moment of its clip instead of its still.

    What is promised, and checked here: the still's own copies are never
    touched, so going back to it is exact; the moment is cut from the camera's
    own clip, kept for this, straight into the three photo sizes, never larger
    than the frame; choosing again starts from the clip again, so no change of
    mind costs anything; and the choice is hidden, kept and checked like
    everything else about an item. What cannot be promised is that a moment of
    the clip is as detailed as the still: the clip is recorded smaller."""

    @classmethod
    def setUpClass(cls):
        from waterfall.app import app
        cls.app = app
        cls.dir = tempfile.mkdtemp(prefix="waterfall-key-")
        point_at(os.path.join(cls.dir, "data"), os.path.join(cls.dir, "data", "media"))
        config.KEEP_ORIGINALS = False
        visible = os.path.join(config.MEDIA_DIR, "Visible", "Days")
        hidden = os.path.join(config.MEDIA_DIR, "Hidden", "Nights")
        fixtures.photo(os.path.join(visible, "IMG_8001.HEIC"), 2016, 1512, "key")
        # The size reported for recent iPhones' Live Photo clips: larger than the
        # small copy made for playing (1080 on its short side).
        cls.clip = fixtures.video(os.path.join(visible, "IMG_8001.MOV"), 1920, 1440, 2, source="testsrc2")
        with open(cls.clip, "rb") as f:
            cls.clip_digest = hashlib.sha256(f.read()).hexdigest()
        fixtures.photo(os.path.join(visible, "IMG_8003.HEIC"), 2016, 1512, "not live")
        # As an iPhone records one held upright: sideways, a turn flag, HDR.
        fixtures.photo(os.path.join(hidden, "IMG_8002.HEIC"), 1512, 2016, "hidden key")
        fixtures.video(os.path.join(hidden, "IMG_8002.MOV"), 640, 480, 2, hdr=True, rotate=90)
        convert_everything()
        auth.set_passwords(ADMIN, None)

    @classmethod
    def tearDownClass(cls):
        config.KEEP_ORIGINALS = True
        point_at(DATA)
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        auth._FAILS.clear()
        point_at(os.path.join(self.dir, "data"), os.path.join(self.dir, "data", "media"))
        config.KEEP_ORIGINALS = False
        for name in ("IMG_8001.HEIC", "IMG_8002.HEIC"):      # every test starts from the still
            library.choose_key_photo(item_named(name)["id"], None)

    def admin(self):
        c = self.app.test_client()
        self.assertEqual(c.post("/api/login", json={"password": ADMIN}, headers={"X-Waterfall": "1"}).status_code, 200)
        return c

    def choose(self, c, name, frame):
        r = c.post("/api/admin/key-photo", json={"id": item_named(name)["id"], "frame": frame},
                   headers={"X-Waterfall": "1"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def copies(self, key, folder=""):
        found = {}
        for name in ("t.webp", "m.webp", "l.webp"):
            with open(os.path.join(media.deriv_dir(key), folder, name), "rb") as f:
                found[name] = hashlib.sha256(f.read()).hexdigest()
        return found

    def frames(self, video, wanted):
        """Those frames of a video, decoded exactly, in one pass: {n: picture}."""
        from PIL import Image
        out = tempfile.mkdtemp(dir=self.dir)
        pick = "+".join(f"eq(n\\,{n})" for n in sorted(wanted))
        subprocess.run([config.FFMPEG, "-nostdin", "-loglevel", "error", "-i", video, "-vf",
                        f"select={pick},format=rgb24", "-fps_mode", "passthrough", os.path.join(out, "%d.png")],
                       check=True)
        found = {n: Image.open(os.path.join(out, f"{i}.png")).convert("RGB")
                 for i, n in enumerate(sorted(wanted), 1)}
        shutil.rmtree(out, ignore_errors=True)
        return found

    @staticmethod
    def apart(a, b):
        from PIL import ImageChops, ImageStat
        return sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / 3

    def test_the_clip_as_taken_is_kept_beside_the_copies_and_never_served(self):
        still = item_named("IMG_8001.HEIC")
        folder = media.deriv_dir(still["key"])
        with open(os.path.join(folder, "clip.mov"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), self.clip_digest, "the clip byte for byte")
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.clip))),
                         ["IMG_8001.HEIC.waterfall.txt", "IMG_8003.HEIC.waterfall.txt"],
                         "it is not left in the folder: the folders hold stand-ins only")
        self.assertEqual(still["sizes"]["clip"], os.path.getsize(os.path.join(folder, "clip.mov")))
        self.assertEqual(library.counts()["paired"], 0)
        self.assertGreaterEqual(library.connect().execute(
            "SELECT copy_bytes FROM items WHERE id=?", (still["id"],)).fetchone()["copy_bytes"],
            still["sizes"]["clip"], "the room it takes is counted")
        for c in (self.app.test_client(), self.admin()):
            for name in ("clip.mov", "key.json", "k-000000000000/clip.mov"):
                self.assertEqual(c.get(f"/m/{PIPELINE}/{still['key']}/{name}").status_code, 404, name)

    def test_a_moment_becomes_the_key_photo_and_the_still_is_not_touched(self):
        c = self.admin()
        still = item_named("IMG_8001.HEIC")
        before = self.copies(still["key"])
        choices = c.get(f"/api/admin/key-photo/{still['id']}").get_json()
        self.assertEqual((choices["from"], choices["size"], choices["chosen"]), ("clip", [1920, 1440], None))
        self.assertEqual(len(choices["frames"]), 60)
        self.assertEqual(choices["frames"], sorted(choices["frames"]))
        now = self.choose(c, "IMG_8001.HEIC", 30)
        self.assertRegex(now["kf"], r"^k-[0-9a-f]{12}$")
        self.assertEqual((now["w"], now["h"]), (1920, 1440), "shown at the moment's own size, the clip's whole frame")
        self.assertEqual(now["key_photo"]["from"], "clip")
        self.assertAlmostEqual(now["key_photo"]["time"], choices["frames"][30], places=4)
        feed = c.get("/api/feed?order=new&limit=100").get_json()["items"]
        shown = next(i for i in feed if i["id"] == still["id"])
        self.assertEqual((shown["kf"], shown["w"], shown["h"], shown["ph"]), (now["kf"], 1920, 1440, now["ph"]))
        self.assertNotIn("kf", next(i for i in feed if i["id"] == item_named("IMG_8003.HEIC")["id"]))
        sizes = {}
        from PIL import Image
        for name in ("t", "m", "l"):
            r = c.get(f"/m/{PIPELINE}/{still['key']}/{now['kf']}/{name}.webp")
            self.assertEqual((r.status_code, r.mimetype), (200, "image/webp"))
            self.assertIn("immutable", r.headers["Cache-Control"])
            sizes[name] = Image.open(io.BytesIO(r.data)).size
        self.assertEqual(sizes, {"t": (400, 300), "m": (1680, 1260), "l": (1920, 1440)},
                         "the photo sizes, and never larger than the frame")
        self.assertEqual(self.copies(still["key"]), before, "the still's own copies, byte for byte")
        self.assertEqual(c.get(f"/m/{PIPELINE}/{still['key']}/l.webp").status_code, 200,
                         "and they are still there to go back to")
        found = c.get(f"/api/item/{still['id']}").get_json()
        self.assertEqual(found["key_photo"]["still"], [2016, 1512])
        self.assertEqual(c.get(f"/api/admin/key-photo/{still['id']}").get_json()["chosen"], 30)

    def test_the_key_photo_is_the_moment_chosen_cut_from_the_clip_as_taken(self):
        c = self.admin()
        still = item_named("IMG_8001.HEIC")
        now = self.choose(c, "IMG_8001.HEIC", 40)
        from PIL import Image
        made = Image.open(os.path.join(media.deriv_dir(still["key"]), now["kf"], "l.webp")).convert("RGB")
        kept = self.frames(os.path.join(media.deriv_dir(still["key"]), "clip.mov"), (10, 34, 39, 40, 41, 46))
        that = self.apart(made, kept[40])
        self.assertLess(that, 3, "the frame chosen, through one compression only")
        for other in (39, 41, 34, 46, 10):
            self.assertGreater(self.apart(made, kept[other]), that + 2, f"not frame {other}")
        # The whole of the camera's frame: the small copy has less of it.
        small = self.frames(os.path.join(media.deriv_dir(still["key"]), "live.mp4"), (40,))[40]
        self.assertEqual((made.size, small.size), ((1920, 1440), (1440, 1080)))

    def test_changing_ones_mind_costs_nothing(self):
        c = self.admin()
        key = item_named("IMG_8001.HEIC")["key"]
        first = self.choose(c, "IMG_8001.HEIC", 12)
        made = self.copies(key, first["kf"])
        second = self.choose(c, "IMG_8001.HEIC", 50)
        self.assertNotEqual(second["kf"], first["kf"], "a new picture has a new address")
        self.assertEqual(sorted(n for n in os.listdir(media.deriv_dir(key)) if n.startswith("k-")), [second["kf"]],
                         "the moment chosen before is not kept")
        again = self.choose(c, "IMG_8001.HEIC", 12)
        self.assertEqual(again["kf"], first["kf"])
        self.assertEqual(self.copies(key, again["kf"]), made,
                         "the same moment again is the same picture, byte for byte: every choice starts from the clip")

    def test_original_puts_the_still_back_exactly(self):
        c = self.admin()
        still = item_named("IMG_8001.HEIC")
        before = self.copies(still["key"])
        row = lambda: dict(library.connect().execute(
            "SELECT width, height, placeholder FROM items WHERE id=?", (still["id"],)).fetchone())
        was = row()
        self.choose(c, "IMG_8001.HEIC", 20)
        self.assertNotEqual(row(), was)
        back = self.choose(c, "IMG_8001.HEIC", None)
        self.assertEqual((back["kf"], back["key_photo"]), (None, None))
        self.assertEqual(row(), was, "shown at its own size, with its own blur, again")
        self.assertEqual(self.copies(still["key"]), before)
        left = os.listdir(media.deriv_dir(still["key"]))
        self.assertFalse([n for n in left if n.startswith("k-") or n == "key.json"], left)
        feed = c.get("/api/feed?order=new&limit=100").get_json()["items"]
        self.assertNotIn("kf", next(i for i in feed if i["id"] == still["id"]))

    def test_a_hidden_live_photos_key_photo_is_hidden_and_upright(self):
        c = self.admin()
        still = item_named("IMG_8002.HEIC")
        choices = c.get(f"/api/admin/key-photo/{still['id']}").get_json()
        self.assertEqual(choices["size"], [480, 640], "a clip stored sideways is offered upright")
        now = self.choose(c, "IMG_8002.HEIC", 15)
        self.assertEqual((now["w"], now["h"]), (480, 640))
        url = f"/m/{PIPELINE}/{still['key']}/{now['kf']}/m.webp"
        self.assertEqual(self.app.test_client().get(url).status_code, 404, "knowing the address is not enough")
        self.assertEqual(c.get(url).status_code, 200)
        every = json.dumps(self.app.test_client().get("/api/feed?limit=100").get_json()) \
            + json.dumps(self.app.test_client().get("/api/sections").get_json())
        self.assertNotIn(now["kf"], every)
        hidden = c.get("/api/sections?realm=hidden").get_json()["sections"]
        self.assertEqual([s["cover"].get("kf") for s in hidden if s["name"] == "Nights"], [now["kf"]],
                         "a section's cover is its newest item as it is shown")

    def test_only_the_admin_and_only_from_our_own_page(self):
        still = item_named("IMG_8001.HEIC")
        stranger, c = self.app.test_client(), self.admin()
        self.assertEqual(stranger.get(f"/api/admin/key-photo/{still['id']}").status_code, 403)
        self.assertEqual(stranger.post("/api/admin/key-photo", json={"id": still["id"], "frame": 3},
                                       headers={"X-Waterfall": "1"}).status_code, 403)
        self.assertEqual(c.post("/api/admin/key-photo", json={"id": still["id"], "frame": 3}).status_code, 400,
                         "without our own header")
        for body in ({"id": still["id"], "frame": "3"}, {"id": str(still["id"]), "frame": 3},
                     {"id": still["id"], "frame": 1.5}, {"frame": 3}):
            self.assertEqual(c.post("/api/admin/key-photo", json=body, headers={"X-Waterfall": "1"}).status_code,
                             400, body)
        self.assertEqual(c.post("/api/admin/key-photo", json={"id": still["id"], "frame": 60},
                                headers={"X-Waterfall": "1"}).status_code, 400, "past the last frame")
        self.assertEqual(c.post("/api/admin/key-photo", json={"id": still["id"], "frame": -1},
                                headers={"X-Waterfall": "1"}).status_code, 400)
        plain = item_named("IMG_8003.HEIC")["id"]
        r = c.post("/api/admin/key-photo", json={"id": plain, "frame": 1}, headers={"X-Waterfall": "1"})
        self.assertEqual(r.status_code, 400, "a photo with no clip has no other moment")
        self.assertIn("Live Photo", r.get_json()["error"])
        self.assertEqual(c.get(f"/api/admin/key-photo/{plain}").status_code, 400)
        self.assertEqual(c.get("/api/admin/key-photo/999999").status_code, 404)
        self.assertNotIn("kf", c.get(f"/api/item/{still['id']}").get_json(), "nothing refused changed anything")

    def test_only_the_admin_may_choose_and_on_either_wall(self):
        # Asked for outright: choosing a key photo is for the admin, on the
        # Visible wall and the Hidden one alike, and for nobody else.
        walls = {"visible": item_named("IMG_8001.HEIC"), "hidden": item_named("IMG_8002.HEIC")}

        def asks(c, still):
            return (c.get(f"/api/admin/key-photo/{still['id']}").status_code,
                    c.post("/api/admin/key-photo", json={"id": still["id"], "frame": 3},
                           headers={"X-Waterfall": "1"}).status_code)

        admin = self.admin()
        for wall, still in walls.items():
            self.assertEqual(asks(admin, still), (200, 200), f"the admin, on the {wall} wall")
            self.choose(admin, still["name"], None)
        ticket = admin.post("/api/admin/upload-ticket", headers={"X-Waterfall": "1"}).get_json()["ticket"]
        stranger = self.app.test_client()
        for wall, still in walls.items():
            self.assertEqual(asks(stranger, still), (403, 403), f"anyone, on the {wall} wall")
            r = stranger.post("/api/admin/key-photo", json={"id": still["id"], "frame": 3},
                              headers={"X-Waterfall": "1", "X-Upload-Ticket": ticket})
            self.assertEqual(r.status_code, 403, "a ticket to go on uploading is not the admin")
        real = time.time
        try:
            time.time = lambda: real() + config.ADMIN_IDLE + 60
            for wall, still in walls.items():
                self.assertEqual(asks(admin, still), (403, 403), f"the admin left alone too long, {wall} wall")
        finally:
            time.time = real
        auth.set_passwords(None, VIEWER)
        try:
            viewer = self.app.test_client()
            self.assertEqual(viewer.post("/api/login", json={"password": VIEWER},
                                         headers={"X-Waterfall": "1"}).get_json()["role"], "viewer")
            for wall, still in walls.items():
                self.assertEqual(asks(viewer, still), (403, 403), f"someone with the viewing password, {wall} wall")
        finally:
            auth.set_passwords(None, None, clear_viewer=True)
        for still in walls.values():
            self.assertNotIn("kf", item_named(still["name"]), "nothing refused changed anything")

    def test_the_choice_outlives_the_index(self):
        c = self.admin()
        now = self.choose(c, "IMG_8001.HEIC", 25)
        scratch = os.path.join(self.dir, "rebuilt")
        os.makedirs(scratch, exist_ok=True)
        if not os.path.exists(os.path.join(scratch, "d")):
            os.symlink(os.path.join(self.dir, "data", "d"), os.path.join(scratch, "d"))
        library.close()
        auth.forget_cached()
        config.DATA_DIR, config.DB_PATH = scratch, os.path.join(scratch, "waterfall.db")
        try:
            convert_everything()
            shown = next(i for i in library.feed("visible", None, "new", 1, 0, 100) if i.get("kf"))
            self.assertEqual((shown["kf"], shown["w"], shown["h"]), (now["kf"], 1920, 1440))
        finally:
            library.close()
            shutil.rmtree(scratch, ignore_errors=True)
            point_at(os.path.join(self.dir, "data"), os.path.join(self.dir, "data", "media"))

    def test_a_damaged_key_photo_is_let_go_of_and_the_still_shown(self):
        c = self.admin()
        still = item_named("IMG_8001.HEIC")
        now = self.choose(c, "IMG_8001.HEIC", 33)
        with open(os.path.join(media.deriv_dir(still["key"]), now["kf"], "m.webp"), "r+b") as f:
            f.truncate(100)                         # what a power cut can leave
        found = library.verify()
        self.assertEqual(found["damaged"], 1)
        convert_everything()
        self.assertNotIn("kf", item_named("IMG_8001.HEIC"), "the still is shown again, not a broken picture")
        self.assertEqual(library.verify()["damaged"], 0, "and nothing is found again next time")
        self.assertEqual(c.get(f"/api/admin/key-photo/{still['id']}").get_json()["chosen"], None)
        self.assertRegex(self.choose(c, "IMG_8001.HEIC", 33)["kf"], r"^k-", "the moment can be chosen again")

    def test_a_live_photo_whose_clip_was_not_kept_is_cut_from_its_small_copy(self):
        # Converted by a version that kept the small copy of the clip only.
        c = self.admin()
        still = item_named("IMG_8001.HEIC")
        kept = os.path.join(media.deriv_dir(still["key"]), "clip.mov")
        aside = kept + ".aside"
        os.rename(kept, aside)
        try:
            choices = c.get(f"/api/admin/key-photo/{still['id']}").get_json()
            self.assertEqual((choices["from"], choices["size"]), ("copy", [1440, 1080]))
            now = self.choose(c, "IMG_8001.HEIC", 5)
            self.assertEqual((now["key_photo"]["from"], now["w"], now["h"]), ("copy", 1440, 1080))
        finally:
            os.rename(aside, kept)

    def test_with_the_full_size_files_kept_the_clip_is_cut_where_it_lies(self):
        config.KEEP_ORIGINALS = True
        folder = os.path.join(config.MEDIA_DIR, "Visible", "Kept")
        fixtures.photo(os.path.join(folder, "IMG_8004.HEIC"), 2016, 1512, "kept")
        clip = fixtures.video(os.path.join(folder, "IMG_8004.MOV"), 640, 480, 2)
        convert_everything()
        c = self.admin()
        still = item_named("IMG_8004.HEIC")
        self.assertFalse([n for n in os.listdir(media.deriv_dir(still["key"])) if n.startswith("clip.")])
        self.assertEqual(c.get(f"/api/admin/key-photo/{still['id']}").get_json()["from"], "clip")
        self.assertEqual(self.choose(c, "IMG_8004.HEIC", 8)["key_photo"]["from"], "clip")
        self.assertTrue(os.path.exists(clip), "and it is left where it is")


class TestUploads(unittest.TestCase):
    """Sending files from the admin page: in pieces, admin only, and never
    over anything that is already there."""

    @classmethod
    def setUpClass(cls):
        from waterfall.app import app
        cls.app = app
        cls.dir = tempfile.mkdtemp(prefix="waterfall-upload-")
        point_at(os.path.join(cls.dir, "data"), os.path.join(cls.dir, "data", "media"))
        auth.set_passwords(ADMIN, None)
        cls.photo = fixtures.photo(os.path.join(cls.dir, "one.jpg"), 1200, 900, "upload")
        with open(cls.photo, "rb") as f:
            cls.bytes = f.read()

    @classmethod
    def tearDownClass(cls):
        point_at(DATA)
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        auth._FAILS.clear()

    def admin(self):
        c = self.app.test_client()
        r = c.post("/api/login", json={"password": ADMIN}, headers={"X-Waterfall": "1"})
        self.assertEqual(r.status_code, 200)
        return c

    def send(self, c, path, data, offset=0, total=None, realm="visible", upload_id="0123456789abcdef", **extra):
        headers = {"X-Waterfall": "1", "X-Upload-Path": path, "X-Upload-Id": upload_id,
                   "X-Upload-Offset": str(offset), "X-Upload-Total": str(len(data) if total is None else total)}
        headers.update(extra)
        return c.post(f"/api/admin/upload?realm={realm}", data=data, headers=headers)

    def where(self, *parts):
        return os.path.join(config.MEDIA_DIR, *parts)

    def test_only_the_admin_and_only_from_our_own_page(self):
        anyone = self.app.test_client()
        self.assertEqual(self.send(anyone, "x.jpg", self.bytes).status_code, 403)
        c = self.admin()
        r = c.post("/api/admin/upload?realm=visible", data=self.bytes,
                   headers={"X-Upload-Path": "x.jpg", "X-Upload-Id": "0123456789abcdef",
                            "X-Upload-Offset": "0", "X-Upload-Total": str(len(self.bytes))})
        self.assertEqual(r.status_code, 400, "without our own header it is another site's form")
        self.assertFalse(os.path.exists(self.where("Visible", "x.jpg")))

    def test_a_file_in_pieces_is_whole_at_the_end_and_unseen_until_then(self):
        c = self.admin()
        data, cut = self.bytes, len(self.bytes) // 2
        first = self.send(c, "Trips%2FNorway%2FIMG_1.jpg", data[:cut], 0, len(data), X_Upload_Modified="1700000000")
        self.assertEqual(first.get_json(), {"have": cut, "done": False})
        folder = self.where("Visible", "Trips", "Norway")
        self.assertEqual([n for n in os.listdir(folder) if not n.startswith(".")], [],
                         "half a file has a hidden name: the scanner and the door do not see it")
        self.assertEqual(library.scan()["added"], 0)
        # The same piece sent twice (a retry) is not written twice.
        again = self.send(c, "Trips%2FNorway%2FIMG_1.jpg", data[cut:cut + 10], 0 + 5, len(data)).get_json()
        self.assertEqual((again["have"], again["done"], again["resume"]), (cut, False, True))
        last = self.send(c, "Trips%2FNorway%2FIMG_1.jpg", data[cut:], cut, len(data)).get_json()
        self.assertEqual((last["done"], last["skipped"], last["name"]), (True, False, "IMG_1.jpg"))
        with open(os.path.join(folder, "IMG_1.jpg"), "rb") as f:
            self.assertEqual(f.read(), data)
        self.assertEqual(os.listdir(folder), ["IMG_1.jpg"])
        self.assertEqual(library.scan()["added"], 1)

    def test_an_upload_carries_on_with_its_ticket_after_the_admin_has_gone(self):
        c = self.admin()
        ticket = c.post("/api/admin/upload-ticket", headers={"X-Waterfall": "1"}).get_json()["ticket"]
        self.assertEqual(self.app.test_client().post("/api/admin/upload-ticket",
                                                     headers={"X-Waterfall": "1"}).status_code, 403)
        data, cut = self.bytes, len(self.bytes) // 2
        self.assertEqual(self.send(c, "Long%2Fv.jpg", data[:cut], 0, len(data), upload_id="8" * 16).status_code, 200)
        # The admin's sign-in lapses or is signed out of. The page still holds the ticket.
        gone = self.app.test_client()
        self.assertEqual(self.send(gone, "Long%2Fv.jpg", data[cut:], cut, len(data), upload_id="8" * 16).status_code, 403)
        last = self.send(gone, "Long%2Fv.jpg", data[cut:], cut, len(data), upload_id="8" * 16,
                         **{"X-Upload-Ticket": ticket})
        self.assertEqual((last.status_code, last.get_json()["done"]), (200, True))
        with open(self.where("Visible", "Long", "v.jpg"), "rb") as f:
            self.assertEqual(f.read(), data)
        # The ticket opens nothing else.
        for path in ("/api/admin/status", "/api/feed?realm=hidden"):
            self.assertEqual(gone.get(path, headers={"X-Upload-Ticket": ticket}).status_code, 403, path)
        self.assertEqual(self.send(gone, "Long%2Fw.jpg", data, **{"X-Upload-Ticket": "forged.ticket.value"}).status_code, 403)

    def test_the_date_the_device_gave_is_kept(self):
        c = self.admin()
        r = self.send(c, "Dated%2Fd.jpg", self.bytes, **{"X-Upload-Modified": "1700000000"})
        self.assertTrue(r.get_json()["done"])
        self.assertEqual(int(os.path.getmtime(self.where("Visible", "Dated", "d.jpg"))), 1700000000)

    def test_nothing_is_overwritten_and_nothing_is_sent_twice(self):
        c = self.admin()
        self.assertTrue(self.send(c, "Same%2Fa.jpg", self.bytes).get_json()["done"])
        # The same file again: recognised from its first piece, nothing stored.
        twice = self.send(c, "Same%2Fa.jpg", self.bytes[:100], 0, len(self.bytes), upload_id="1" * 16).get_json()
        self.assertEqual((twice["done"], twice["skipped"]), (True, True))
        # A different file with that name: kept, under a new one.
        other = self.bytes + b"different"
        kept = self.send(c, "Same%2Fa.jpg", other, upload_id="2" * 16).get_json()
        self.assertEqual((kept["skipped"], kept["name"]), (False, "a (2).jpg"))
        with open(self.where("Visible", "Same", "a.jpg"), "rb") as f:
            self.assertEqual(f.read(), self.bytes)
        # Once converted, the full-size file is a stand-in: still recognised.
        config.KEEP_ORIGINALS = False
        try:
            convert_everything()
        finally:
            config.KEEP_ORIGINALS = True
        self.assertTrue(os.path.exists(self.where("Visible", "Same", "a.jpg.waterfall.txt")))
        late = self.send(c, "Same%2Fa.jpg", self.bytes[:100], 0, len(self.bytes), upload_id="3" * 16).get_json()
        self.assertEqual((late["done"], late["skipped"]), (True, True))

    def test_a_last_piece_sent_again_because_its_answer_was_lost_is_a_finished_file(self):
        # Seen from Safari on a Mac: the server took every piece and said so,
        # and the page never heard. A page that sends the last piece again must
        # be told the file is there, not that the upload is unknown.
        c = self.admin()
        half = len(self.bytes) // 2
        first = self.send(c, "Lost%2Fb.jpg", self.bytes[:half], 0, len(self.bytes), upload_id="4" * 16).get_json()
        self.assertEqual((first["have"], first["done"]), (half, False))
        self.assertTrue(self.send(c, "Lost%2Fb.jpg", self.bytes[half:], half, len(self.bytes), upload_id="4" * 16).get_json()["done"])
        again = self.send(c, "Lost%2Fb.jpg", self.bytes[half:], half, len(self.bytes), upload_id="4" * 16)
        self.assertEqual(again.status_code, 200)
        self.assertEqual((again.get_json()["done"], again.get_json()["name"]), (True, "b.jpg"))
        self.assertEqual(os.listdir(self.where("Visible", "Lost")), ["b.jpg"], "one file, and nothing half-made beside it")
        with open(self.where("Visible", "Lost", "b.jpg"), "rb") as f:
            self.assertEqual(f.read(), self.bytes)
        # A piece of an upload that really is unknown is still refused.
        self.assertEqual(self.send(c, "Lost%2Fc.jpg", b"x" * 10, 10, 30, upload_id="5" * 16).status_code, 409)

    def test_asked_to_close_after_answering_the_answer_gives_no_length(self):
        # A page that was not hearing its answers asks for the connection to be
        # closed after each one. The server ends an answer of no stated length
        # by closing, so that is how it is given.
        c = self.admin()
        plain = self.send(c, "Close%2Fa.jpg", self.bytes, upload_id="6" * 16)
        self.assertEqual((plain.status_code, plain.headers.get("Content-Length")), (200, str(len(plain.get_data()))))
        closing = self.send(c, "Close%2Fb.jpg", self.bytes, upload_id="7" * 16, **{"X-Upload-Close": "1"})
        self.assertEqual(closing.status_code, 200)
        self.assertIsNone(closing.headers.get("Content-Length"))
        self.assertEqual((closing.get_json()["done"], closing.get_json()["name"]), (True, "b.jpg"))
        with open(self.where("Visible", "Close", "b.jpg"), "rb") as f:
            self.assertEqual(f.read(), self.bytes)

    def test_pieces_go_by_fetch_and_stop_stops_at_once(self):
        # No test here can click. These keep three cures from being undone.
        # (1) Every piece goes by fetch(). Safari on an iPhone never finished
        # an XMLHttpRequest that carried a piece of 512 KB or more, over
        # Tailscale or the home network, however the server answered: the
        # answer arrived whole and the request stayed open (0 of 63).
        # fetch() finished. The Mac's Safari showed the same signs to the NAS.
        js = self.app.test_client().get("/static/app.js").get_data(as_text=True)
        self.assertNotIn("new XMLHttpRequest", js)
        send = js[js.index("async function upRequest("):js.index("function upPatience(")]
        self.assertIn("await fetch('/api/admin/upload?realm=' + job.realm", send)
        self.assertIn("body: bytes", send, "a piece is sent from memory")
        self.assertNotIn("job.file", send)
        # (2) Stop used to wait for the piece in hand, which on a stalled
        # upload was for ever as far as anyone watching could tell.
        stop = js[js.index("function upStop()"):js.index("// One piece.")]
        self.assertIn("going.abort()", stop)
        self.assertIn("wake()", stop)
        self.assertIn("up.flying.add(going);", send)
        self.assertIn("stop.addEventListener('click', upStop)", js)
        self.assertIn("const state = up.stopped ? 'stopped'", js, "it says so at once")
        # (3) A piece that goes unanswered makes the rest go more carefully:
        # smaller pieces, the connection closed after each answer.
        self.assertIn("if (answer.unanswered && up.care < UP_CARE.length - 1) {", js)
        self.assertIn("if (up.care) headers['X-Upload-Close'] = '1';", send)
        self.assertIn("const size = Math.min(piece, total - offset, UP_CARE[up.care]);", js)
        # And an answer that does not say how much is held is no answer.
        self.assertIn("if (answer.data.done || Number.isFinite(answer.data.have)) {", js)

    def test_only_photos_and_videos_and_only_inside_the_two_walls(self):
        c = self.admin()
        for path, status in (("notes.txt", 415), ("..%2Fescape.jpg", 400), ("a%2F..%2F..%2Fb.jpg", 400),
                             (".hidden.jpg", 400), ("%40eaDir%2Fx.jpg", 400), ("", 400),
                             ("%2F".join(["d"] * 13) + "%2Fdeep.jpg", 400)):
            self.assertEqual(self.send(c, path, self.bytes).status_code, status, path)
        self.assertEqual(self.send(c, "x.jpg", self.bytes, realm="elsewhere").status_code, 400)
        self.assertEqual(self.send(c, "x.jpg", self.bytes, upload_id="../../x").status_code, 400)
        self.assertEqual(self.send(c, "x.jpg", self.bytes, total=10).status_code, 400)
        self.assertEqual(self.send(c, "x.jpg", self.bytes, offset=7, total=len(self.bytes) + 7,
                                   upload_id="4" * 16).status_code, 409,
                         "a later piece of an upload nobody began")
        self.assertTrue(self.send(c, "Secret%2Fh.jpg", self.bytes, realm="hidden").get_json()["done"])
        self.assertTrue(os.path.exists(self.where("Hidden", "Secret", "h.jpg")))
        self.assertEqual([n for n in os.listdir(self.where("Visible")) if n in ("x.jpg", "escape.jpg")], [])
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(config.MEDIA_DIR), "b.jpg")))

    def test_one_request_carries_one_piece_and_no_more(self):
        c = self.admin()
        big = b"0" * (uploads.PIECE + 1)
        self.assertEqual(self.send(c, "big.mov", big).status_code, 413)
        # A whole piece, far larger than any other route accepts, is taken.
        whole = self.send(c, "big.mov", big[:-1], 0, uploads.PIECE * 2, upload_id="7" * 16)
        self.assertEqual(whole.get_json(), {"have": uploads.PIECE, "done": False})
        os.remove(self.where("Visible", ".big.mov.part-" + "7" * 16))
        self.assertFalse(os.path.exists(self.where("Visible", "big.mov")))
        # Every other route still takes nothing larger than a password.
        from waterfall.app import MAX_BODY
        r = c.post("/api/admin/tag", data=b"x" * (MAX_BODY + 1),
                   headers={"X-Waterfall": "1", "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413)

    def test_five_hundred_files_chosen_in_one_go_all_arrive(self):
        # As the page sends them: a few at a time, each in two pieces.
        jobs = list(range(500))
        lock, problems = threading.Lock(), []

        def sender():
            c = self.admin()
            while True:
                with lock:
                    if not jobs:
                        return
                    n = jobs.pop()
                data = b"picture number %d " % n * 8
                cut = len(data) // 2
                for offset, piece in ((0, data[:cut]), (cut, data[cut:])):
                    r = self.send(c, f"Bulk%2FIMG_{n:04d}.jpg", piece, offset, len(data), upload_id=f"{n:016x}")
                    if r.status_code != 200:
                        with lock:
                            problems.append((n, r.status_code))

        threads = [threading.Thread(target=sender) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(problems, [])
        names = sorted(os.listdir(self.where("Visible", "Bulk")))
        self.assertEqual(len(names), 500)
        self.assertEqual((names[0], names[-1]), ("IMG_0000.jpg", "IMG_0499.jpg"))
        with open(self.where("Visible", "Bulk", "IMG_0499.jpg"), "rb") as f:
            self.assertEqual(f.read(), b"picture number 499 " * 8)
        shutil.rmtree(self.where("Visible", "Bulk"))

    def test_what_an_abandoned_upload_leaves_is_cleared_after_a_day(self):
        c = self.admin()
        self.send(c, "Left%2Fgone.mov", b"half of it", 0, 1000, upload_id="5" * 16)
        self.send(c, "Left%2Fgoing.mov", b"half of it", 0, 1000, upload_id="6" * 16)
        folder = self.where("Visible", "Left")
        old = os.path.join(folder, ".gone.mov.part-" + "5" * 16)
        os.utime(old, (time.time() - 2 * 86400,) * 2)
        self.assertEqual(library.sweep_partials(), 1)
        self.assertEqual(os.listdir(folder), [".going.mov.part-" + "6" * 16], "one still arriving is left alone")


class TestImportDoor(unittest.TestCase):
    """The only way files get in: WebDAV on its own port, admin password only."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="waterfall-door-")
        point_at(os.path.join(cls.dir, "data"))            # its own library; MEDIA_DIR is inside it
        config.MEDIA_DIR = os.path.join(cls.dir, "data", "media")
        config.ensure_roots()
        config.KEEP_ORIGINALS = True
        auth.set_passwords(ADMIN, None)
        cls.nudges = []
        cls.server = dav.serve(on_change=lambda: cls.nudges.append(1), bind="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.photo = os.path.join(cls.dir, "one.jpg")
        fixtures.photo(cls.photo, 1200, 900, "door", when="2024:05:05 10:00:00")
        with open(cls.photo, "rb") as f:
            cls.bytes = f.read()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        point_at(DATA)
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        auth._FAILS.clear()

    def ask(self, method, path, body=None, password=ADMIN, headers=None, user="anything", timeout=20):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        h = dict(headers or {})
        if password is not None:
            h["Authorization"] = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r.status, data, dict(r.getheaders())

    def names(self, path):
        status, xml, _ = self.ask("PROPFIND", path, headers={"Depth": "1"})
        self.assertEqual(status, 207)
        hrefs = [e.text for e in ET.fromstring(xml).iter("{DAV:}href")]
        return [h for h in hrefs if h.rstrip("/") != path.rstrip("/")]

    def test_only_the_admin_password_opens_it(self):
        self.assertEqual(self.ask("PROPFIND", "/", password=None)[0], 401)
        self.assertEqual(self.ask("PROPFIND", "/", password="wrong")[0], 401)
        self.assertEqual(self.ask("PUT", "/Visible/x.jpg", body=b"data", password="wrong")[0], 401)
        self.assertFalse(os.path.exists(os.path.join(config.MEDIA_DIR, "Visible", "x.jpg")))
        self.assertEqual(self.ask("PROPFIND", "/", user="")[0], 207, "the username is ignored")
        status, _, headers = self.ask("OPTIONS", "/", password=None)
        self.assertEqual(status, 200)
        self.assertIn("1", headers["DAV"])

    def test_a_length_below_zero_is_refused_and_nothing_is_read(self):
        # "Content-Length: -1" used to mean: read whatever is sent, into memory,
        # until the sender stops. Asked without the password, too.
        self.assertEqual(self.ask("PUT", "/Visible/neg.jpg", password=None, headers={"Content-Length": "-1"})[0], 401)
        self.assertEqual(self.ask("PUT", "/Visible/neg.jpg", headers={"Content-Length": "-1"})[0], 400)
        self.assertEqual(self.ask("PUT", "/Visible/neg.jpg", headers={"Content-Length": "many"})[0], 400)
        self.assertFalse(os.path.exists(os.path.join(config.MEDIA_DIR, "Visible", "neg.jpg")))

    def test_nothing_large_is_read_from_someone_without_the_password(self):
        # They announce ten gigabytes and send none of it. The answer must come
        # at once, not after waiting to be sent it.
        started = time.time()
        for method, expect in (("OPTIONS", 200), ("PROPFIND", 401), ("PUT", 401)):
            status = self.ask(method, "/Visible/big.mov", password=None, headers={"Content-Length": str(10 ** 10)})[0]
            self.assertEqual(status, expect, method)
        self.assertLess(time.time() - started, 10)

    def _small_door(self, clients: int, waiting: int):
        saved = dav.MAX_CLIENTS, dav.MAX_WAITING
        dav.MAX_CLIENTS, dav.MAX_WAITING = clients, waiting
        try:
            server = dav._Server(("127.0.0.1", 0), dav.Handler)
        finally:
            dav.MAX_CLIENTS, dav.MAX_WAITING = saved
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, server.server_address[1]

    def _until(self, what, seconds=10):
        """Wait for the door to get there, however busy the machine is. A fixed
        pause is a guess about speed, and a loaded build machine proves it wrong."""
        deadline = time.time() + seconds
        while not what():
            self.assertLess(time.time(), deadline, "the door never reached the expected state")
            time.sleep(0.01)

    def test_only_so_many_connections_are_served_at_once(self):
        server, port = self._small_door(2, 0)
        idle = []

        def answer():
            with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                try:
                    s.sendall(b"OPTIONS / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                    return s.recv(64)
                except OSError:
                    return b""
        try:
            self.assertTrue(answer().startswith(b"HTTP/1.1 200"))
            self._until(lambda: server._serving == 0)   # that one has really finished, not only answered
            for _ in range(2):                      # two that connect and then say nothing
                idle.append(socket.create_connection(("127.0.0.1", port), timeout=5))
            self._until(lambda: server._serving == 2)
            self.assertEqual(answer(), b"", "with no room to wait, a third is turned away at once")
            for s in idle:
                s.close()
            self._until(lambda: server._serving == 0)
            self.assertTrue(answer().startswith(b"HTTP/1.1 200"), "and served again once they have gone")
        finally:
            for s in idle:
                s.close()
            server.shutdown()
            server.server_close()

    def test_a_connection_beyond_those_waits_its_turn_and_is_served(self):
        server, port = self._small_door(1, 1)
        try:
            first = socket.create_connection(("127.0.0.1", port), timeout=5)    # served, and saying nothing
            self._until(lambda: server._serving == 1)
            second = socket.create_connection(("127.0.0.1", port), timeout=5)   # waits
            second.sendall(b"OPTIONS / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            self._until(lambda: len(server._waiting) == 1)
            third = socket.create_connection(("127.0.0.1", port), timeout=5)    # no room even to wait
            third.settimeout(10)
            try:
                self.assertEqual(third.recv(64), b"", "past the waiting room, a connection is turned away")
            except ConnectionError:
                pass
            second.settimeout(0.3)
            with self.assertRaises(TimeoutError, msg="the one waiting is not answered before its turn"):
                second.recv(64)
            first.close()                           # its place passes to the one waiting
            second.settimeout(10)
            self.assertTrue(second.recv(64).startswith(b"HTTP/1.1 200"))
            for s in (second, third):
                s.close()
            self._until(lambda: server._serving == 0)       # and every place is given back
        finally:
            server.shutdown()
            server.server_close()

    def test_five_hundred_at_once_are_all_served(self):
        # A bulk copy started in one go. None is refused; they take turns.
        self.assertEqual(dav.MAX_CLIENTS + dav.MAX_WAITING, 500)
        # This test is both ends of five hundred connections, so it needs twice
        # the open files the door itself does.
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = 4096 if hard == resource.RLIM_INFINITY else min(4096, hard)
        if soft != resource.RLIM_INFINITY and soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
            self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        if resource.getrlimit(resource.RLIMIT_NOFILE)[0] not in (resource.RLIM_INFINITY,) \
                and resource.getrlimit(resource.RLIMIT_NOFILE)[0] < 2048:
            self.skipTest("this machine allows too few open files to be both ends of 500 connections")
        auth._PROVEN.clear()
        results, lock = [], threading.Lock()

        def one(n):
            try:
                status = self.ask("PUT", f"/Visible/bulk/{n:03d}.jpg", body=b"photo %d" % n, timeout=120)[0]
            except OSError as exc:
                status = type(exc).__name__
            with lock:
                results.append(status)

        self.assertEqual(self.ask("MKCOL", "/Visible/bulk")[0], 201)
        threads = [threading.Thread(target=one, args=(n,)) for n in range(500)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(set(results), key=str), [201], results)
        folder = os.path.join(config.MEDIA_DIR, "Visible", "bulk")
        self.assertEqual(len(os.listdir(folder)), 500)
        with open(os.path.join(folder, "499.jpg"), "rb") as f:
            self.assertEqual(f.read(), b"photo 499")
        shutil.rmtree(folder)

    def test_it_says_what_the_admin_may_do_and_uses_proper_lock_names(self):
        status, xml, _ = self.ask("PROPFIND", "/Visible/", headers={"Depth": "0"})
        may = {e.tag.split("}")[1] for e in ET.fromstring(xml).iter() if e.tag.startswith("{DAV:}")
               and e.tag.split("}")[1] in ("write", "write-content", "bind", "unbind")}
        self.assertEqual(may, {"write", "write-content", "bind", "unbind"})
        status, xml, headers = self.ask("LOCK", "/Visible/locked.jpg", body=b"<lockinfo/>")
        self.assertEqual(status, 201)
        token = headers["Lock-Token"].strip("<>")
        self.assertRegex(token, r"^opaquelocktoken:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        status, _, headers = self.ask("PUT", "/Visible/locked.jpg", body=self.bytes)
        self.assertEqual(status, 204)
        self.assertRegex(headers["ETag"], r'^"[0-9a-f]+-[0-9a-f]+"$')
        self.assertEqual(self.ask("DELETE", "/Visible/locked.jpg")[0], 204)

    def _raw(self, lines: list[str], wait: float = 5.0):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=wait)
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        return s

    def test_a_client_that_asks_before_sending_is_told_no_before_it_sends(self):
        # A NAS's own file manager uploads like this: "Expect: 100-continue",
        # no password until it is asked for one, and no way of sending the
        # file a second time. Told "continue" and then 401, it gives up and
        # reports a lack of privileges. It has to be told 401 FIRST.
        word = base64.b64encode(f"x:{ADMIN}".encode()).decode()
        asking = ["PUT /Visible/asked.jpg HTTP/1.1", "Host: x", "Expect: 100-continue",
                  f"Content-Length: {len(self.bytes)}"]
        s = self._raw(asking)
        first = s.recv(4096)
        self.assertTrue(first.startswith(b"HTTP/1.1 401"), first[:40])
        self.assertIn(b'WWW-Authenticate: Basic realm="Waterfall import"', first)
        self.assertNotIn(b"100 Continue", first)
        s.close()
        self.assertFalse(os.path.exists(os.path.join(config.MEDIA_DIR, "Visible", "asked.jpg")))
        # Asked again, with the password: now it is told to go ahead, and the file is taken.
        s = self._raw(asking + [f"Authorization: Basic {word}"])
        self.assertTrue(s.recv(4096).startswith(b"HTTP/1.1 100 Continue"))
        s.sendall(self.bytes)
        self.assertTrue(s.recv(4096).startswith(b"HTTP/1.1 201"))
        s.close()
        with open(os.path.join(config.MEDIA_DIR, "Visible", "asked.jpg"), "rb") as f:
            self.assertEqual(f.read(), self.bytes)
        self.assertEqual(self.ask("DELETE", "/Visible/asked.jpg")[0], 204)
        # A wrong password is also told no before anything is sent, and counts as one guess.
        wrong = base64.b64encode(b"x:not-it").decode()
        s = self._raw(asking + [f"Authorization: Basic {wrong}"])
        self.assertTrue(s.recv(4096).startswith(b"HTTP/1.1 401"))
        s.close()
        self.assertEqual(len(auth._FAILS.get("127.0.0.1", [])), 1)

    def test_many_requests_at_once_with_the_right_password_are_all_served(self):
        # What a file manager does when it copies a folder. Six used to get in
        # and the rest were told 401, which it reports as a permission error.
        auth._PROVEN.clear()                       # as after a restart: nothing remembered yet
        together, statuses = threading.Barrier(16), []

        def one():
            together.wait()
            statuses.append(self.ask("PROPFIND", "/Visible/", headers={"Depth": "0"})[0])

        threads = [threading.Thread(target=one) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(statuses, [207] * 16)

    def test_a_refusal_is_written_to_the_log_and_no_name_ever_is(self):
        lines, real = [], dav._say
        dav._say = lines.append
        try:
            self.assertEqual(self.ask("PROPFIND", "/Visible/", headers={"Depth": "0"})[0], 207)
            self.assertEqual(self.ask("PROPFIND", "/Visible/secret-name.jpg")[0], 404)
            self.assertEqual(self.ask("PROPFIND", "/", password=None)[0], 401)
            self.assertEqual(lines, [], "ordinary answers are not written down")
            self.assertEqual(self.ask("PUT", "/Visible/no-such-folder/secret-name.jpg", body=b"x")[0], 409)
            self.assertEqual(self.ask("PUT", "/Visible/secret-name.jpg", body=b"x", password="wrong")[0], 401)
            self.assertEqual(len(lines), 2, lines)
            self.assertIn("PUT answered 409", lines[0])
            self.assertIn("PUT answered 401, wrong password", lines[1])
            config.DAV_LOG = True                  # every request, for finding a fault
            self.assertEqual(self.ask("PUT", "/Visible/secret-name.jpg", body=self.bytes)[0], 201)
            self.assertIn(f"PUT answered 201, {len(self.bytes)} bytes kept", lines[2])
            self.assertEqual(self.ask("DELETE", "/Visible/secret-name.jpg")[0], 204)
            self.assertEqual(len(lines), 4)
            # What a client asks about is written down by name; what it says is not.
            asking = (b'<?xml version="1.0"?><D:propfind xmlns:D="DAV:"><D:prop><D:quota-available-bytes/>'
                      b"<D:owner>secret-name</D:owner></D:prop></D:propfind>")
            self.assertEqual(self.ask("PROPFIND", "/Visible/", body=asking, headers={"Depth": "0"})[0], 207)
            self.assertIn("asks for: quota-available-bytes owner", lines[4])
        finally:
            dav._say, config.DAV_LOG = real, False
        said = "\n".join(lines)
        self.assertNotIn("secret-name", said)
        self.assertNotIn("no-such-folder", said)
        self.assertNotIn(ADMIN, said)

    def test_a_log_nobody_is_reading_does_not_stop_the_door(self):
        # Seen on a NAS: a bulk copy sat at one percentage all night. Whatever
        # collects a container's log can stop reading it, and a line written
        # straight to it then waits for ever, with a thread of the door behind
        # every such line. The door must go on answering, and say afterwards
        # how much it could not write.
        stuck = threading.Event()

        class Unread:
            def write(self, text):
                stuck.wait(60)
                return len(text)

            def flush(self):
                pass

        # Held on to for the whole test: print() does not keep its own hold on
        # the log it is writing to, and one taken away under it crashes Python.
        unread = Unread()
        real, kept = sys.stdout, dav._log_lines.maxsize
        sys.stdout, config.DAV_LOG, dav._log_lines.maxsize = unread, True, 5
        said = io.StringIO()
        try:
            started = time.time()
            for _ in range(40):
                self.assertEqual(self.ask("PROPFIND", "/Visible/", headers={"Depth": "0"}, timeout=5)[0], 207)
            self.assertLess(time.time() - started, 15)
        finally:
            config.DAV_LOG, dav._log_lines.maxsize = False, kept
            sys.stdout = said
            stuck.set()
            dav._say("the log is being read again")
            dav._log_lines.join()
            sys.stdout = real
        self.assertRegex(said.getvalue(), r"import door: \d+ lines were not written: the log was not being read")
        self.assertIn("the log is being read again", said.getvalue())

    def test_a_file_is_on_the_disk_before_it_has_its_name(self):
        # Told 201, the client believes the file is safe. Without this a power
        # cut seconds later could leave the name on an empty or shortened file.
        seen, real = [], os.fsync
        folder = os.path.join(config.MEDIA_DIR, "Visible")

        def spy(fd):
            seen.append([n for n in os.listdir(folder) if "synced" in n])
            return real(fd)

        os.fsync = spy
        try:
            self.assertEqual(self.ask("PUT", "/Visible/synced.jpg", body=self.bytes)[0], 201)
        finally:
            os.fsync = real
        self.assertTrue(seen and seen[0], "it was written to the disk")
        self.assertTrue(all(n.startswith(".synced.jpg.part-") for names in seen for n in names),
                        "while it still had its hidden name")
        self.assertEqual(self.ask("DELETE", "/Visible/synced.jpg")[0], 204)

    def test_a_client_that_goes_away_leaves_one_line_and_no_half_file(self):
        lines, real = [], dav._say
        dav._say = lines.append
        try:
            word = base64.b64encode(f"x:{ADMIN}".encode()).decode()
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
                s.sendall(b"PUT /Visible/gone.jpg HTTP/1.1\r\nHost: x\r\nAuthorization: Basic " + word.encode()
                          + b"\r\nContent-Length: 1000000\r\n\r\n" + b"x" * 1000)
            for _ in range(50):
                if lines:
                    break
                time.sleep(0.1)
        finally:
            dav._say = real
        self.assertEqual(lines, ["PUT ended early, the client went away (1000 of 1000000 bytes had arrived)"])
        self.assertEqual([n for n in os.listdir(os.path.join(config.MEDIA_DIR, "Visible")) if "gone" in n], [])

    def test_a_folder_says_how_much_room_there_is(self):
        status, xml, _ = self.ask("PROPFIND", "/Visible/", headers={"Depth": "0"})
        self.assertEqual(status, 207)
        room = ET.fromstring(xml).find(".//{DAV:}quota-available-bytes")
        self.assertIsNotNone(room, "a client told nothing may assume there is none")
        self.assertGreaterEqual(int(room.text), 0)
        self.assertLessEqual(int(room.text), shutil.disk_usage(config.MEDIA_DIR).free + 64 * 1024 * 1024)

    def test_the_two_roots_are_all_there_is_and_cannot_be_changed(self):
        self.assertEqual(self.names("/"), ["/Visible/", "/Hidden/"])
        self.assertEqual(self.ask("MKCOL", "/Other")[0], 404)
        self.assertEqual(self.ask("PUT", "/loose.jpg", body=b"x")[0], 404)
        self.assertEqual(self.ask("DELETE", "/Hidden")[0], 403)
        self.assertEqual(self.ask("MOVE", "/Visible", headers={"Destination": "/Hidden/Visible"})[0], 403)
        self.assertEqual(self.ask("PUT", "/Visible", body=b"x")[0], 403)
        self.assertTrue(os.path.isdir(os.path.join(config.MEDIA_DIR, "Hidden")))

    def test_a_client_cannot_climb_out_of_the_library(self):
        outside = os.path.join(self.dir, "outside.txt")
        for path in ("/Visible/../../outside.txt", "/Visible/%2e%2e/%2e%2e/outside.txt",
                     "/Visible/a%2f..%2f..%2foutside.txt", "/Visible/..%5coutside.txt"):
            status = self.ask("PUT", path, body=b"escaped")[0]
            self.assertIn(status, (400, 403, 404), path)
        self.assertFalse(os.path.exists(outside))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "data", "outside.txt")))

    def test_upload_convert_and_see_it_only_on_the_right_wall(self):
        self.assertEqual(self.ask("MKCOL", "/Hidden/Trip")[0], 201)
        self.assertEqual(self.ask("MKCOL", "/Hidden/Trip")[0], 405)
        self.assertEqual(self.ask("MKCOL", "/Hidden/No/Parent")[0], 409)
        before = len(self.nudges)
        self.assertEqual(self.ask("PUT", "/Hidden/Trip/IMG_7000.jpg", body=self.bytes)[0], 201)
        self.assertEqual(len(self.nudges), before + 1, "an arrival must prompt a rescan")
        with open(os.path.join(config.MEDIA_DIR, "Hidden", "Trip", "IMG_7000.jpg"), "rb") as f:
            self.assertEqual(f.read(), self.bytes, "what arrives must be exactly what was sent")
        self.assertEqual(self.ask("GET", "/Hidden/Trip/IMG_7000.jpg")[1], self.bytes)
        self.assertEqual(self.names("/Hidden/Trip/"), ["/Hidden/Trip/IMG_7000.jpg"])
        self.assertEqual(convert_everything().get("ready"), 1)
        name = lambda i: library.item(i, True)["name"]
        self.assertNotIn("IMG_7000.jpg", [name(i) for i in ids("visible")])
        self.assertIn("IMG_7000.jpg", [name(i) for i in ids("hidden")])
        self.assertEqual(item_named("IMG_7000.jpg")["section_path"], "Trip")

    def test_moving_between_walls_changes_who_sees_it_without_reconverting(self):
        self.ask("MKCOL", "/Visible/Moves")
        self.ask("PUT", "/Visible/Moves/IMG_7001.jpg", body=self.bytes + b"\x00move")
        convert_everything()
        self.assertIn("IMG_7001.jpg", [library.item(i, True)["name"] for i in ids("visible")])
        self.ask("MKCOL", "/Hidden/Moved")
        status = self.ask("MOVE", "/Visible/Moves/IMG_7001.jpg",
                          headers={"Destination": f"http://127.0.0.1:{self.port}/Hidden/Moved/IMG_7001.jpg"})[0]
        self.assertEqual(status, 201)
        calls = []
        real = media.make_photo
        media.make_photo = lambda *a, **k: calls.append(1) or real(*a, **k)
        try:
            convert_everything()
        finally:
            media.make_photo = real
        self.assertEqual(calls, [], "a move must not cost a conversion")
        self.assertNotIn("IMG_7001.jpg", [library.item(i, True)["name"] for i in ids("visible")])
        self.assertIn("IMG_7001.jpg", [library.item(i, True)["name"] for i in ids("hidden")])
        self.assertEqual(self.ask("DELETE", "/Visible/Moves")[0], 204)
        self.assertEqual(self.ask("DELETE", "/Visible/Moves")[0], 404)

    def test_chunked_uploads_and_overwrites(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        auth_header = "Basic " + base64.b64encode(f"x:{ADMIN}".encode()).decode()
        pieces = [self.bytes[i:i + 7000] for i in range(0, len(self.bytes), 7000)]
        conn.request("PUT", "/Visible/chunked.jpg", body=iter(pieces), encode_chunked=True,
                     headers={"Authorization": auth_header, "Transfer-Encoding": "chunked"})
        r = conn.getresponse()
        r.read()
        # The same connection must still be usable: the body was read exactly.
        conn.request("PROPFIND", "/Visible/chunked.jpg", headers={"Authorization": auth_header, "Depth": "0"})
        r2 = conn.getresponse()
        r2.read()
        conn.close()
        self.assertEqual((r.status, r2.status), (201, 207))
        with open(os.path.join(config.MEDIA_DIR, "Visible", "chunked.jpg"), "rb") as f:
            self.assertEqual(f.read(), self.bytes)
        self.assertEqual(self.ask("PUT", "/Visible/chunked.jpg", body=b"replaced")[0], 204)
        self.assertEqual(self.ask("GET", "/Visible/chunked.jpg")[1], b"replaced")
        self.ask("DELETE", "/Visible/chunked.jpg")

    def test_half_arrived_files_are_never_seen(self):
        folder = os.path.join(config.MEDIA_DIR, "Visible")
        partial = os.path.join(folder, ".IMG_7002.jpg.part-abcd1234")
        with open(partial, "wb") as f:
            f.write(self.bytes[:1000])
        # A client that locks a name before sending it leaves an empty file for a moment.
        self.assertEqual(self.ask("LOCK", "/Visible/IMG_7003.jpg", body=b"<lockinfo/>")[0], 201)
        self.assertEqual(os.path.getsize(os.path.join(folder, "IMG_7003.jpg")), 0)
        try:
            self.assertNotIn("/Visible/.IMG_7002.jpg.part-abcd1234", self.names("/Visible/"))
            scanned = library.scan()
            names = [r["name"] for r in library.connect().execute("SELECT name FROM items")]
            self.assertNotIn(".IMG_7002.jpg.part-abcd1234", names)
            self.assertNotIn("IMG_7003.jpg", names, "an empty placeholder is not a photo")
            self.assertEqual(scanned["added"], 0)
        finally:
            os.remove(partial)
            self.assertEqual(self.ask("UNLOCK", "/Visible/IMG_7003.jpg")[0], 204)
            self.ask("DELETE", "/Visible/IMG_7003.jpg")

    def test_a_malformed_upload_is_refused_and_leaves_nothing(self):
        status = self.ask("PUT", "/Visible/bad.jpg", body=b"zz\r\nnot chunked at all\r\n",
                          headers={"Transfer-Encoding": "chunked"})[0]
        self.assertEqual(status, 400)
        self.assertEqual([n for n in os.listdir(os.path.join(config.MEDIA_DIR, "Visible")) if "bad.jpg" in n], [])

    def test_the_stand_in_can_be_read_through_the_door(self):
        config.KEEP_ORIGINALS = False
        try:
            self.ask("MKCOL", "/Visible/Kept")
            self.ask("PUT", "/Visible/Kept/IMG_7005.jpg", body=self.bytes + b"\x00stand-in")
            convert_everything()
        finally:
            config.KEEP_ORIGINALS = True
        self.assertEqual(self.names("/Visible/Kept/"), ["/Visible/Kept/IMG_7005.jpg.waterfall.txt"])
        text = self.ask("GET", "/Visible/Kept/IMG_7005.jpg.waterfall.txt")[1].decode()
        self.assertIn("stands in for IMG_7005.jpg", text)
        self.assertEqual(self.ask("DELETE", "/Visible/Kept")[0], 204)

    def test_removed_files_leave_the_index_and_their_copies_are_swept_later(self):
        self.ask("PUT", "/Visible/IMG_7004.jpg", body=self.bytes + b"\x00sweep")
        convert_everything()
        key = item_named("IMG_7004.jpg")["key"]
        self.assertEqual(self.ask("DELETE", "/Visible/IMG_7004.jpg")[0], 204)
        library.scan()
        self.assertIsNone(library.connect().execute("SELECT 1 FROM items WHERE name='IMG_7004.jpg'").fetchone())
        self.assertEqual(library.collect_garbage(), 0, "a week's grace: a moved file must find its copies")
        self.assertTrue(os.path.isdir(media.deriv_dir(key)))
        self.assertEqual(library.collect_garbage(grace=-1), 1)
        self.assertFalse(os.path.exists(media.deriv_dir(key)))

    def test_it_refuses_until_the_admin_password_exists(self):
        saved = library.get_setting("admin_hash")
        library.set_setting("admin_hash", "")
        try:
            self.assertEqual(self.ask("PROPFIND", "/")[0], 503)
        finally:
            library.set_setting("admin_hash", saved)


if __name__ == "__main__":
    unittest.main()

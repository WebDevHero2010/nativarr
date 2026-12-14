"""Make the README screenshots from a demo library of invented titles with generated artwork.

    pip install -r requirements.txt playwright cairocffi && playwright install chromium
    python scripts/screenshots.py            # writes docs/screenshots/*.png

Nothing here touches a real library or Plex server: the files are empty placeholders, the media details are
made up, and the app runs against a temporary config folder.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import random
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "screenshots"
WORK = Path(tempfile.mkdtemp(prefix="nativarr-demo-"))
os.environ["NATIVARR_CONFIG_DIR"] = str(WORK / "config")
os.environ["NATIVARR_CACHE_DIR"] = str(WORK / "cache")
sys.path.insert(0, str(ROOT))

PORT = 8499
GB = 1_000_000_000
SHOWN = "/media"  # paths as they'd appear in a real install; files really live under WORK/media


def real(path: str | Path) -> Path:
    return WORK / "media" / os.path.relpath(str(path), SHOWN)

# ---------------------------------------------------------------- invented library

MOVIES = [
    # title, year, kind of file
    ("Neon Harbor", 2021, "uhd_ok"),
    ("The Glass Orchard", 2018, "h264_big"),
    ("Paper Moons", 2015, "h264_dts"),
    ("Starfall Protocol", 2023, "av1"),
    ("Quiet Waters", 2009, "ass"),
    ("Echoes of Saturn", 2020, "dv7"),
    ("The Last Signal", 2017, "bluray4k"),
    ("Midnight Cartographers", 2012, "hi10p"),
    ("Copper Valley", 1998, "avi"),
    ("Wildflower Season", 2022, "hevc_ok"),
    ("Iron Lantern", 2016, "played_transcode"),
    ("Northbound", 2011, "broken"),
]
SHOWS = [("Harborlight", 2019, [(1, 1, "Arrival"), (1, 2, "Low Tide"), (1, 3, "The Keeper")]),
         ("The Orbit Club", 2021, [(2, 5, "Escape Velocity")])]

PALETTES = [
    ((0.05, 0.10, 0.25), (0.95, 0.35, 0.55), (0.30, 0.90, 0.95)),
    ((0.10, 0.20, 0.12), (0.95, 0.80, 0.45), (0.55, 0.85, 0.50)),
    ((0.12, 0.08, 0.20), (0.85, 0.85, 0.95), (0.60, 0.50, 0.95)),
    ((0.02, 0.02, 0.06), (1.00, 0.55, 0.20), (0.95, 0.90, 0.80)),
    ((0.05, 0.18, 0.25), (0.55, 0.80, 0.90), (0.95, 0.95, 0.90)),
    ((0.15, 0.05, 0.08), (0.95, 0.70, 0.30), (0.80, 0.30, 0.25)),
]


def poster(path: Path, title: str, seed: int) -> None:
    """Simple original artwork: gradient sky, a big moon or sun, layered hills and the title."""
    import cairocffi as cairo
    rnd = random.Random(seed)
    bg, accent, light = PALETTES[seed % len(PALETTES)]
    w, h = 600, 900
    surf = cairo.ImageSurface(cairo.FORMAT_RGB24, w, h)
    c = cairo.Context(surf)
    g = cairo.LinearGradient(0, 0, 0, h)
    g.add_color_stop_rgb(0, *bg)
    g.add_color_stop_rgb(1, *[min(1, v * 0.5 + a * 0.35) for v, a in zip(bg, accent)])
    c.set_source(g)
    c.paint()
    for _ in range(60):  # stars
        c.set_source_rgba(*light, rnd.uniform(0.2, 0.8))
        c.arc(rnd.uniform(0, w), rnd.uniform(0, h * 0.55), rnd.uniform(0.8, 2.2), 0, 2 * math.pi)
        c.fill()
    cx, cy, r = rnd.uniform(160, 440), rnd.uniform(220, 360), rnd.uniform(90, 150)
    rg = cairo.RadialGradient(cx, cy, r * 0.2, cx, cy, r * 1.8)
    rg.add_color_stop_rgba(0, *accent, 0.55)
    rg.add_color_stop_rgba(1, *accent, 0)
    c.set_source(rg)
    c.arc(cx, cy, r * 1.8, 0, 2 * math.pi)
    c.fill()
    c.set_source_rgb(*accent)
    c.arc(cx, cy, r, 0, 2 * math.pi)
    c.fill()
    for layer in range(3):  # hills
        base = h * (0.62 + layer * 0.09)
        shade = 0.35 + layer * 0.22
        c.set_source_rgb(*[v * (1 - shade) for v in bg])
        c.move_to(0, h)
        c.line_to(0, base)
        x = 0
        while x <= w:
            c.line_to(x, base - rnd.uniform(10, 70) * (1 - layer * 0.25))
            x += rnd.uniform(40, 110)
        c.line_to(w, base)
        c.line_to(w, h)
        c.close_path()
        c.fill()
    c.select_font_face("DejaVu Serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    words = title.upper().split()
    lines, line = [], ""
    for word in words:
        if len(line) + len(word) > 11 and line:
            lines.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    lines.append(line)
    size = 58
    y = h - 70 - (len(lines) - 1) * (size + 6)
    for ln in lines:
        c.set_font_size(size)
        x_bearing, _, width, _, _, _ = c.text_extents(ln)
        c.move_to((w - width) / 2 - x_bearing, y)
        c.set_source_rgb(*light)
        c.show_text(ln)
        y += size + 6
    path.parent.mkdir(parents=True, exist_ok=True)
    surf.write_to_png(str(path))


def media(kind: str) -> tuple[dict, float]:
    """Made-up ffprobe results for each kind of file, and the size in GB."""
    def v(codec, w, hgt, depth=8, hdr=None, dv=None, level=None, fps=23.976, profile=None):
        return {"codec": codec, "profile": profile, "width": w, "height": hgt, "bit_depth": depth,
                "pix_fmt": "yuv420p10le" if depth == 10 else "yuv420p", "level": level, "interlaced": False,
                "fps": fps, "bitrate": 0, "hdr": hdr, "dv_profile": dv}

    def a(codec, ch=6, profile=None, default=True):
        return {"codec": codec, "profile": profile, "channels": ch, "language": "eng", "bitrate": 640000,
                "default": default, "title": None}

    def s(codec):
        return {"codec": codec, "language": "eng", "forced": False, "default": False, "title": None}

    table = {
        "uhd_ok": (v("hevc", 3840, 2160, 10, "hdr10", level=5.1, profile="Main 10"),
                   [a("truehd", 8, "TrueHD + Atmos"), a("ac3", 6, default=False)], [s("hdmv_pgs_subtitle")], 52.4),
        "h264_big": (v("h264", 1920, 1040, profile="High", level=4.1), [a("ac3")], [s("subrip")], 11.8),
        "h264_dts": (v("h264", 1920, 800, profile="High", level=4.1), [a("dts", 6, "DTS")], [s("subrip")], 9.6),
        "av1": (v("av1", 3840, 1608, 10, "hdr10", profile="Main"), [a("opus")], [], 14.2),
        "ass": (v("hevc", 1920, 1080, 10, profile="Main 10", level=4.1), [a("aac", 2)], [s("ass")], 2.9),
        "dv7": (v("hevc", 3840, 2160, 10, "dolby_vision", 7, 5.1, profile="Main 10"),
                [a("truehd", 8, "TrueHD + Atmos")], [s("hdmv_pgs_subtitle")], 61.3),
        "bluray4k": (v("hevc", 3840, 1600, 10, "hdr10", level=5.1, profile="Main 10"),
                     [a("dts", 8, "DTS-HD MA + DTS:X"), a("ac3", 6, default=False)], [s("subrip")], 14.7),
        "hi10p": (v("h264", 1280, 720, 10, profile="High 10", level=5.1), [a("flac", 2)], [s("ass")], 1.4),
        "avi": (v("mpeg4", 720, 480, profile="Advanced Simple Profile"), [a("mp3", 2)], [], 1.1),
        "hevc_ok": (v("hevc", 1920, 1080, 10, profile="Main 10", level=4.1), [a("eac3")], [s("subrip")], 3.8),
        "played_transcode": (v("hevc", 3840, 2160, 10, "hdr10", level=5.1, profile="Main 10"),
                             [a("eac3", 6)], [s("subrip")], 18.9),
        "episode": (v("h264", 1920, 1080, profile="High", level=4.0), [a("eac3")], [s("subrip")], 2.3),
        # Mislabeled level, like many anime encodes: fits 5.1 but says 6.2.
        "episode_hevc": (v("hevc", 1920, 1080, 10, profile="Main 10", level=6.2), [a("eac3")], [], 1.2),
    }
    vid, aud, subs, size = table[kind]
    minutes = {"episode": 47, "episode_hevc": 44}.get(kind, 120)
    bitrate = int(size * GB * 8 / (minutes * 60))
    info = {"container": "avi" if kind == "avi" else "matroska,webm", "duration": minutes * 60.0,
            "size": int(size * GB), "bitrate": bitrate, "video": [vid], "audio": aud, "subtitles": subs,
            "attachments": 0}
    return info, size


DEEP_BLURAY = {"ok": True, "frames": 50, "tier": "Main", "level": 5.1, "coded_size": "3840×1600",
               "dolby_vision_rpu": False, "dolby_vision_el": False, "t35_metadata": False, "delimiters": True,
               "header_mismatch": [], "nal_types": {"0": 26, "1": 21, "20": 3, "32": 4, "33": 4, "34": 4,
                                                    "35": 50, "39": 10}, "sei_types": {}}


def seed() -> dict:
    from nativarr import analyze, config, db, profiles

    lib_movies, lib_tv = Path(SHOWN) / "Movies", Path(SHOWN) / "TV Shows"
    s = config.Settings(libraries=[config.Library(path=str(lib_movies), type="movies"),
                                   config.Library(path=str(lib_tv), type="tv")],
                        scan_interval_hours=0, check_for_updates=False, min_file_size_mb=700,
                        plex_url="http://192.168.1.81:32400",
                        path_mappings=[config.PathMapping(plex="/volume1/Plex", local="/media")])
    config.save(s)
    prof = profiles.get(s.device_profile)
    ids = {}

    def add(path: Path, kind: str, library: Path, lib_type: str, extra: dict | None = None, error: str = ""):
        real(path).parent.mkdir(parents=True, exist_ok=True)
        real(path).touch()
        if error:
            fid = db.execute("INSERT INTO files (path, library, kind, size, mtime, status, probe_error, scanned_at, "
                             "action) VALUES (?,?,?,?,?, 'error', ?, ?, 'unreadable')",
                             (str(path), str(library), lib_type, int(0.6 * GB), time.time(), error, time.time()))
            return fid
        info, _ = media(kind)
        info.update(extra or {})
        res = analyze.analyze(info, prof, s)
        res["needs"] = analyze.needs(res)
        return db.execute("INSERT INTO files (path, library, kind, size, mtime, probe, analysis, status, savings, "
                          "scanned_at, action) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                          (str(path), str(library), lib_type, info["size"], time.time(), json.dumps(info),
                           json.dumps(res), res["status"], res["savings"]["bytes"] if res["savings"]["candidate"] else 0,
                           time.time(), res["needs"]["kind"]))

    for i, (title, year, kind) in enumerate(MOVIES):
        folder = lib_movies / f"{title} ({year})"
        poster(real(folder / "poster.jpg"), title, i)
        extra = {}
        if kind == "bluray4k":
            extra = {"deep": DEEP_BLURAY}
        if kind == "played_transcode":
            extra = {"playback": {"player": "SHIELD", "video": "transcode", "audio": "transcode",
                                  "at": time.time() - 3600, "when": time.strftime("%b %-d")}}
        error = "EBML header parsing failed: Invalid data found when processing input" if kind == "broken" else ""
        ids[title] = add(folder / f"{title} ({year}).{'avi' if kind == 'avi' else 'mkv'}", kind, lib_movies,
                         "movies", extra, error)
    for j, (show, year, eps) in enumerate(SHOWS):
        folder = lib_tv / f"{show} ({year})"
        poster(real(folder / "poster.jpg"), show, 20 + j)
        for season, ep, name in eps:
            p = folder / f"Season {season:02}" / f"{show} ({year}) - s{season:02}e{ep:02} - {name}.mkv"
            ids[f"{show} {ep}"] = add(p, "episode" if j == 0 else "episode_hevc", lib_tv, "tv")

    # Renames waiting for approval
    now = time.time()
    renames = [
        ("paper.moons.2015.1080p.bluray.x264-GRP/paper.moons.2015.1080p.mkv", "Paper Moons (2015)/Paper Moons (2015).mkv", "plex"),
        ("Starfall.Protocol.2023.2160p.WEB.AV1/Starfall Protocol 2023 2160p.mkv", "Starfall Protocol (2023)/Starfall Protocol (2023).mkv", "plex"),
        ("quiet_waters_2009/quiet waters.mkv", "Quiet Waters (2009)/Quiet Waters (2009).mkv", "filename"),
    ]
    for old, new, src in renames:
        db.execute("INSERT INTO renames (old_path, new_path, source, status, created_at) VALUES (?,?,?, 'pending', ?)",
                   (str(lib_movies / old), str(lib_movies / new), src, now))
    tv_old = lib_tv / "Harborlight" / "harborlight.s01e04.1080p.web.mkv"
    tv_new = lib_tv / "Harborlight (2019)" / "Season 01" / "Harborlight (2019) - s01e04 - Undertow.mkv"
    db.execute("INSERT INTO renames (old_path, new_path, source, status, created_at) VALUES (?,?, 'plex', 'pending', ?)",
               (str(tv_old), str(tv_new), now))

    # Convert queue
    # A remote worker (a laptop with an RTX card) doing the conversions; the NAS keeps the repairs.
    wid = "demo-worker"
    db.execute("INSERT INTO workers (id, name, platform, version, hardware, encoders, address, status, paused, "
               "done, saved, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?)",
               (wid, "Den Laptop", "Windows 11", "0.6.0", json.dumps(["NVIDIA GeForce RTX 4060 Laptop GPU (NVENC)"]),
                json.dumps(["hevc_nvenc", "libx265"]), "192.168.1.40", "Converting", 14, int(31.6 * GB),
                now - 86400 * 3, now + 3600))

    def job(title, status, old_gb, new_gb=None, kind="convert", progress=0.0, message=None, age=0, worker=None,
            encoder="hevc_nvenc"):
        f = db.one("SELECT id, path FROM files WHERE id=?", (ids[title],))
        jid = db.execute("INSERT INTO jobs (file_id, path, status, progress, encoder, old_size, new_size, message, "
                         "created_at, started_at, finished_at, kind, worker) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (f["id"], f["path"], status, progress, encoder, int(old_gb * GB),
                          int(new_gb * GB) if new_gb else None, message, now - age, now - age,
                          now - age if status not in ("queued", "running") else None, kind, worker))
        return jid
    h1 = job("Harborlight 1", "done", 2.31, 0.94, message="Saved 1.4 GB (59%) · Plex was asked to re-read it",
             age=7200, worker=wid)
    for dt, level, text in [(7900, "info", "Queued: convert to HEVC"), (7890, "info", "Sent to Den Laptop"),
                            (7420, "info", "Den Laptop finished encoding with NVIDIA NVENC and copied the result next to the original"),
                            (7415, "info", "Checking the result (readable, HEVC, same length and tracks)"),
                            (7300, "info", "Picture quality: VMAF 95.8 (samples 96.1, 95.2, 96.0); minimum 85 (VMAF scale)"),
                            (7298, "info", "Replaced the original: Harborlight (2019) - s01e01 - Arrival.mkv"),
                            (7297, "info", "Done: Saved 1.4 GB (59%)"),
                            (7265, "info", "Plex was asked to re-read it")]:
        db.execute("INSERT INTO job_events (job_id, at, level, text) VALUES (?,?,?,?)", (h1, now - dt, level, text))
    job("Harborlight 2", "done", 2.27, 0.89, message="Saved", age=5400, worker=wid)
    job("Neon Harbor", "done", 52.4, 52.39, kind="repair", encoder="copy (repair)",
        message="Repaired: stream headers rebuilt, nothing re-encoded", age=3000)
    running = job("The Glass Orchard", "running", 11.8, progress=42.0, worker=wid,
                  message="Den Laptop: NVIDIA NVENC · 6.8× · about 9 min left")
    db.execute("UPDATE workers SET job_id=? WHERE id=?", (running, wid))
    db.execute("UPDATE jobs SET quality='VMAF 95.8' WHERE status='done' AND kind='convert'")
    job("Paper Moons", "queued", 9.6)
    job("Harborlight 3", "queued", 2.3)

    # Playback history
    plays = [("The Orbit Club · S02E05 · Escape Velocity", "The Orbit Club 5", "SHIELD", "Elliott", "transcode",
              "direct play", 1500),
             ("Iron Lantern (2016)", "Iron Lantern", "SHIELD", "Elliott", "transcode", "transcode", 3600),
             ("Neon Harbor (2021)", "Neon Harbor", "SHIELD", "Elliott", "direct play", "direct play", 5200),
             ("Harborlight · S01E02 · Low Tide", "Harborlight 2", "Living Room TV", "Sam", "direct play", "copy", 9000),
             ("Wildflower Season (2022)", "Wildflower Season", "iPhone", "Sam", "direct play", "direct play", 26000),
             ("The Last Signal (2017)", "The Last Signal", "SHIELD", "Elliott", "transcode", "transcode", 90000)]
    for title, key, player, user, vd, ad, age in plays:
        f = db.one("SELECT path FROM files WHERE id=?", (ids[key],))
        db.execute("INSERT INTO playback_events (file_id, path, title, player, user, video, audio, at) "
                   "VALUES (?,?,?,?,?,?,?,?)", (ids[key], f["path"], title, player, user, vd, ad, now - age))
    return ids


def start_server():
    import uvicorn

    from nativarr import converter, main, playback, plex, posters, scanner, updates

    original_find = posters.find_local
    posters.find_local = lambda path, library, kind: original_find(str(real(path)), str(real(library)), kind)

    # Show the hardware of a typical Synology (Intel Quick Sync) and keep background jobs from touching anything.
    def fake_detect(s=None):
        converter.state.update(encoders_available=["hevc_vaapi", "hevc_qsv", "libx265"],
                               hardware=["Intel GPU (VAAPI, /dev/dri/renderD128)"], vaapi_device="/dev/dri/renderD128")
        return converter.state["encoders_available"]
    converter.detect_encoders = fake_detect
    converter.worker_loop = lambda: fake_detect()
    scanner.scheduler_loop = lambda: None
    playback.loop = lambda: None
    updates.loop = lambda: None
    plex.configured = lambda s=None: False  # demo has no Plex server; posters come from the demo artwork
    plex.match_report = lambda *a, **k: {"configured": False}
    server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=PORT, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(50):
        if server.started:
            return
        time.sleep(0.1)
    raise RuntimeError("server didn't start")


async def capture(ids: dict) -> None:
    from playwright.async_api import async_playwright

    from nativarr import converter, playback
    converter.state.update(status="idle", detail="Remote workers are handling conversions", encoder="hevc_vaapi")
    playback.state.update(last_poll=time.time() - 10, watching=1, error=None)
    OUT.mkdir(parents=True, exist_ok=True)
    base = f"http://127.0.0.1:{PORT}/"
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(viewport={"width": 1280, "height": 800}, device_scale_factor=2)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        async def tab(name):
            await page.goto(base)
            await page.wait_for_timeout(600)
            await page.click(f"nav button[data-tab={name}]")
            await page.wait_for_timeout(1500)

        async def shot(name, full=False):
            await page.screenshot(path=str(OUT / f"{name}.png"), full_page=full)

        await tab("overview")
        await shot("overview", full=True)
        await tab("library")
        await page.select_option("#f-needs", "any")
        await page.select_option("#f-sort", "needs")
        await page.wait_for_timeout(1800)  # posters
        await page.set_viewport_size({"width": 1400, "height": 900})
        await shot("library")
        await page.set_viewport_size({"width": 1280, "height": 800})
        await page.select_option("#f-needs", "")
        await page.select_option("#f-sort", "path")
        await page.wait_for_timeout(1200)
        await page.click(f'#file-table a[data-id="{ids["The Last Signal"]}"] >> nth=0')
        await page.wait_for_timeout(1200)
        await page.set_viewport_size({"width": 1280, "height": 1000})
        await shot("details")
        await page.keyboard.press("Escape")
        await page.set_viewport_size({"width": 1280, "height": 800})
        await tab("library")
        await page.click('#lib-view button[data-v="groups"]')
        await page.select_option("#f-sort", "needs")
        await page.wait_for_timeout(1500)
        await shot("shows")
        await page.click('#lib-view button[data-v="files"]')
        await page.select_option("#f-sort", "path")
        await tab("rename")
        await page.click("#rsel-all")
        await page.wait_for_timeout(800)
        await shot("rename")
        await tab("convert")
        await page.set_viewport_size({"width": 1280, "height": 900})
        await shot("convert")
        await page.click(f'#job-table tr.jobrow:has-text("Arrival")')
        await page.wait_for_timeout(800)
        await page.set_viewport_size({"width": 1280, "height": 1300})
        await shot("timeline")
        await page.set_viewport_size({"width": 1280, "height": 900})
        await page.click("#add-worker-btn")
        await page.wait_for_timeout(800)
        await page.set_viewport_size({"width": 1280, "height": 1000})
        await shot("workers")
        await page.set_viewport_size({"width": 1280, "height": 800})
        await tab("playback")
        await shot("playback")
        await tab("settings")
        await page.set_viewport_size({"width": 1280, "height": 1100})
        await shot("settings")
        await browser.close()
        if errors:
            raise RuntimeError(f"page errors: {errors}")


def run() -> None:
    from nativarr import db
    try:
        start_server()  # startup creates the database
        db.init()
        ids = seed()
        asyncio.run(capture(ids))
        print("Screenshots written to", OUT)
    finally:
        shutil.rmtree(WORK, ignore_errors=True)


if __name__ == "__main__":
    run()

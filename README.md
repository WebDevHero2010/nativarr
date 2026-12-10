<p align="center"><img src="nativarr/static/icon.svg" width="80" alt="Nativarr"></p>

<h1 align="center">Nativarr</h1>

<p align="center">Make every file in your Plex library direct play on your devices, use less disk space, and keep names tidy.</p>

<p align="center"><img src="docs/screenshots/overview.png" width="900" alt="Nativarr's Overview page: library totals, space that could be saved, and the findings that will cause transcoding"></p>

---

Nativarr is a free, open-source, self-hosted app (MIT license) that runs in Docker on your NAS or any computer. It:

- **Checks every movie and episode against your playback device** (NVIDIA Shield TV built in) and tells you which files will make Plex transcode, and why.
- **Shrinks files to HEVC** in a background queue, using your GPU when there is one (Intel Quick Sync, AMD or NVIDIA), and only keeps the result if it's verified and actually smaller.
- **Finds and repairs files the Shield refuses to play.** A deep check reads the video's internal headers to catch problems the normal scan can't see. **Repair** rebuilds those headers in minutes without re-encoding, and **Make test clip** lets you try a fix on your TV first.
- **Watches real playback.** Every 30 seconds it reads Plex's Now Playing list, flags any file Plex actually transcoded, and keeps a history of recent plays per player and user.
- **Renames files the Plex way**, using Plex's own match (or the file name if Plex isn't connected). You approve every rename, subtitles move with the video, and every rename can be undone.
- **Helps you deal with unreadable files** (usually interrupted downloads): it explains the problem in plain language and lets you ignore or delete them.

Developed and tested on a Synology DS918+ with an NVIDIA Shield TV Pro (2019).

> Nativarr is not affiliated with or endorsed by Plex, Inc., NVIDIA or Synology.

## Screenshots

The screenshots use a demo library of invented titles with generated artwork.

| | |
|---|---|
| **Library:** every file with its codecs, size, possible savings and status<br><img src="docs/screenshots/library.png" alt="Library page listing files with posters, codecs, sizes and direct play status"> | **File details:** media info, findings and the deep check<br><img src="docs/screenshots/details.png" alt="File details with a Blu-ray style 4K warning, deep check results and Repair and Make test clip buttons"> |
| **Convert:** the queue, with before and after sizes<br><img src="docs/screenshots/convert.png" alt="Convert page showing a running conversion at 42 percent, queued files and finished files with before and after sizes"> | **Playback:** how Plex really streamed each recent play<br><img src="docs/screenshots/playback.png" alt="Playback page listing recent plays with player, user and whether video and audio were direct played or transcoded"> |
| **Rename:** Plex-style names, approved one by one<br><img src="docs/screenshots/rename.png" alt="Rename page with current and suggested names"> | **Settings:** libraries, Plex, converting and scanning<br><img src="docs/screenshots/settings.png" alt="Settings page with libraries, device, Plex connection and path mappings"> |

## What it checks (NVIDIA Shield profile)

| Finding | Severity | Why |
|---|---|---|
| AV1 video | Transcode | The Shield has no AV1 hardware decoder |
| 10-bit H.264 (Hi10P) | Transcode | No hardware decoding |
| HEVC level above 5.1, or 4:2:2 / 4:4:4 color | Transcode | Beyond what the Shield's decoder supports |
| Dolby Vision profile other than 5, 7 or 8 | Transcode | Not supported |
| Dolby Vision profile 7 | Info | Plays, but only as HDR10 |
| No playable audio track | Transcode | Plex has to convert the audio |
| Some audio tracks can't play | Warning or Info | A warning when it's the default track |
| ASS/SSA styled subtitles | Warning | May be burned in, which forces a transcode |
| Very high bitrate | Warning | May buffer, especially over Wi-Fi |
| AVI or MPEG-TS container, older codecs, interlaced video | Info | Plays, but remuxing or converting is recommended |
| H.264 and older codecs | Info | Space-saving candidate for HEVC (files that are already very efficiently compressed are left alone) |
| Blu-ray style 4K stream (frame delimiters, repeated headers) *(deep check)* | Warning | In testing, 4K files like this didn't direct play on a Shield until repaired. Make a test clip first |
| HEVC High tier *(deep check)* | Warning | Some players refuse it |
| Stream headers stored in the file don't match the video *(deep check)* | Warning | Players that rely on the stored copy may fail to start; **Repair** rebuilds them |
| Hidden Dolby Vision layers in a file labeled HDR10 *(deep check)* | Warning | Can break playback outside Dolby Vision mode |
| Plex transcoded this file during real playback *(playback check)* | Transcode | Proof that the file or that player's settings need attention |

The deep check only reads the first frames of a file, so it takes a few seconds. Run it on one file from its details, or on every 4K file with **Deep check 4K files** on the Overview.

Device profiles are plain JSON. To add your own device, copy `nativarr/profiles/nvidia_shield_2019.json` into `/config/profiles/`, change its `id` and `name`, and edit the rest.

## How it keeps your files safe

**Converting to HEVC**

1. The file is encoded into the cache folder, capped below the original's bitrate so it can't come out bigger. Intel and AMD GPUs aim for the estimated size; NVIDIA and software encoding use the Quality setting within that cap. All audio, subtitle and chapter tracks are copied unchanged.
2. The new file is checked: it must be readable, contain HEVC video, be the same length (within 1%), and keep every audio and subtitle track.
3. It must be at least 20% smaller (adjustable). If not, the original is kept and Nativarr stops suggesting that file.
4. Only then is the original replaced, atomically, in the same folder. Set a **backup folder** in Settings if you want to keep originals.

Conversions run during the hours you choose (1–7 AM by default). The Convert page shows progress, speed and time left. A conversion freezes while someone is watching Plex, or when you click **Pause**, and carries on from the same point afterwards. If the container restarts, an unfinished conversion starts over.

**Repairing** copies the whole file with the video's stream headers rebuilt, without re-encoding, then goes through the same checks before replacing the original. Repairs start right away instead of waiting for the schedule.

**Renaming** never overwrites an existing file, stays inside your library folders, and can be undone from the Rename page.

**Deleting** (from a file's details) asks first. When the shared folder has Synology's Recycle Bin turned on, deleted files go there so they can be restored.

## Install on a Synology NAS

You'll need DSM 7.2 or later with **Container Manager** installed. Intel Plus models such as the DS918+, DS920+ and DS224+ can convert with Quick Sync; other models work too, just with slower software conversion.

1. **Make the folders.** In File Station, create `docker/nativarr/config` and `docker/nativarr/cache` under your `docker` shared folder. The cache needs free space roughly the size of your largest movie.
2. **Find your user ID.** Nativarr should run as your DSM user so the files it writes belong to you. Over SSH, run `id yourusername`, which prints something like `uid=1026 gid=100`. Without SSH: in **Control Panel → Task Scheduler**, create a **User-defined script** task that runs as `root` with `id yourusername > /volume1/docker/nativarr/id.txt`, run it once, then read `id.txt` in File Station. `1026` / `100` is the usual first admin account on DSM 7.
3. **Create the project.** In Container Manager, go to **Project → Create**. Name it `nativarr`, set the path to `/volume1/docker/nativarr`, choose **Create docker-compose.yml**, and paste this:

   ```yaml
   services:
     nativarr:
       image: ghcr.io/webdevhero2010/nativarr:latest
       container_name: nativarr
       restart: unless-stopped
       ports:
         - "8484:8484"
       environment:
         - PUID=1026
         - PGID=100
         - TZ=America/New_York
       devices:
         - /dev/dri:/dev/dri
       volumes:
         - /volume1/docker/nativarr/config:/config
         - /volume1/docker/nativarr/cache:/cache
         - /volume1/video:/media
   ```

   Change `/volume1/video` to the shared folder that holds your movies and TV shows, exactly as File Station shows it under **Properties → Location** (capital letters matter). Set `TZ` to your time zone. On models without an Intel GPU, remove the two `devices` lines.

   When Container Manager asks about **Web portal settings**, leave Web Station off.
4. **Open Nativarr** at `http://YOUR-NAS-IP:8484`.
5. **Settings → Libraries:** click **Add folder** and pick your movies folder (for example `/media/Movies`) and TV folder (`/media/TV Shows`). Choose the right type for each and save.
6. **Optional, recommended: connect Plex.** Enter `http://YOUR-NAS-IP:32400` and your [Plex token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/), then click **Test connection**. Plex sees your files at `/volume1/video/...` while Nativarr sees `/media/...`, so add a path mapping from `/volume1/video` to `/media`. If you're not sure what it should be, click **Check file matching**: Nativarr compares file names on both sides and suggests the mapping. Then click **Import from Plex** to link each library to its Plex section, and save.
7. Go to **Overview → Scan library**. The first scan of a large library can take an hour or more; later scans only check new or changed files.

With Plex connected, Nativarr can use Plex's matches for renaming, show posters, refresh Plex after changes, pause conversions during playback, and watch real playback.

**Hardware check:** the Convert page shows what Nativarr is using, for example "Intel GPU (VAAPI, /dev/dri/renderD128)". If it says no GPU was found, check that the `devices` lines are in the compose file, and run `ls -l /dev/dri` over SSH to confirm that `renderD128` exists. Nativarr adds itself to that device's group automatically.

## Updating

Nativarr shows its version next to its name and changes it to **Update available** when a newer version is published (it checks GitHub every 6 hours; you can turn this off in Settings). To update on Synology:

1. In Container Manager, open **Project → nativarr** and click **Stop**.
2. Click **Action → Clean**. This removes the old container only; your settings and scan results stay in `/config`.
3. On the **Image** tab, select `ghcr.io/webdevhero2010/nativarr:latest` and click **Delete**.
4. Back on the project, click **Build**, then **Start**. The newest image is downloaded.

**Build** alone reuses the image already on the NAS, which is why step 3 is needed. On other Docker hosts: `docker compose pull && docker compose up -d`.

## Hardware encoding

Nativarr runs a tiny test encode at startup and uses the fastest encoder that works: NVIDIA NVENC, then VAAPI (Intel or AMD graphics), then Intel Quick Sync (QSV), then software x265. The image includes Jellyfin's open-source ffmpeg build, which bundles the Intel and AMD drivers.

| Hardware | Encoder | What to add to the compose file |
|---|---|---|
| Intel graphics: most Celeron J/N Synology models, NUCs, Intel desktops | VAAPI or QSV | `devices: ["/dev/dri:/dev/dri"]` |
| AMD Radeon graphics, or a Ryzen APU with built-in Radeon graphics | VAAPI | `devices: ["/dev/dri:/dev/dri"]` |
| NVIDIA GeForce, Quadro or RTX (GTX 950 / 1050 or newer for HEVC) | NVENC | The NVIDIA settings below |
| No GPU: AMD Ryzen Synology (DS923+, DS1522+), Atom C, Xeon D, Raspberry Pi, Docker on a Mac | Software x265 | Nothing; conversions are slow, everything else is unaffected |

**NVIDIA:** install the NVIDIA driver and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) on the host, then add this to the `nativarr` service:

```yaml
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: all
              capabilities: [gpu]
```

On Unraid, install the **Nvidia Driver** plugin, add `--runtime=nvidia` to Extra Parameters, and set the `NVIDIA_VISIBLE_DEVICES` variable to your GPU's ID (or `all`).

**More than one GPU:** Nativarr tries every `/dev/dri/renderD*` device and uses the first one that works. To prefer a specific card, set `vaapi_device` in `/config/settings.json` (for example `/dev/dri/renderD129`). To choose between NVENC and VAAPI, use **Settings → Converting → Encoder**.

## Other systems

Any Docker host works the same way: Linux, Windows (Docker Desktop), macOS (Docker Desktop, software encoding only), Unraid, TrueNAS or QNAP. Use the `docker-compose.yml` in this repository and change the volume paths.

Running without Docker (for development):

```bash
pip install -r requirements.txt   # also needs ffmpeg and ffprobe on your PATH (or set NATIVARR_FFMPEG / NATIVARR_FFPROBE)
NATIVARR_CONFIG_DIR=./data/config NATIVARR_CACHE_DIR=./data/cache python -m nativarr
```

## Settings by environment variable

| Variable | Default | Purpose |
|---|---|---|
| `PUID` / `PGID` | `0` | User and group to run as |
| `TZ` | `UTC` | Time zone, used for the conversion schedule |
| `NATIVARR_PORT` | `8484` | Web port |
| `NATIVARR_USERNAME` / `NATIVARR_PASSWORD` | not set | Turns on a login prompt for the web page. Recommended if anyone else is on your network, since Nativarr can rename, replace and delete files. If only the password is set, any user name is accepted |
| `NATIVARR_CONFIG_DIR` / `NATIVARR_CACHE_DIR` | `/config`, `/cache` | Data folders |
| `NATIVARR_FFMPEG` / `NATIVARR_FFPROBE` | the bundled build | Use a different ffmpeg |
| `NATIVARR_LOG_LEVEL` | `INFO` | `DEBUG` for more detail |

Everything else is set on the Settings page and saved to `/config/settings.json`.

## Privacy

Nativarr has no accounts, analytics or telemetry. It only connects to:

- **Your Plex server**, if you connect it, using the token you enter. The token is stored in `/config/settings.json` and never shown again in the web page.
- **GitHub**, every 6 hours, to read the latest version number from this repository. Nothing about you or your library is sent. Turn it off with **Settings → Check GitHub for new versions**.

## Upgrading from Directarr

This project was called **Directarr** before version 0.3.0. To upgrade, change the image line in your compose file to `ghcr.io/webdevhero2010/nativarr:latest` and start the project again. Your existing `/config` folder works as it is: settings, scan results and posters carry over, and old `DIRECTARR_` environment variables are still read. You can rename the host folders to `nativarr` too, but you don't need to.

## Roadmap

- More device profiles (Apple TV 4K, Roku, Fire TV, Chromecast with Google TV, phones and browsers), with a "works on all my devices" mode
- Quick fixes without a full re-encode: add an AC3 track next to DTS/TrueHD, convert ASS/PGS subtitles to SRT, remux AVI to MKV
- Remove unwanted audio and subtitle languages
- Duplicate finder
- Remote worker, so a faster PC can do the encoding over the network
- Notifications (Discord, Apprise)

## Contributing

Issues and pull requests are welcome. Run the tests with:

```bash
pip install -r requirements.txt pytest
pytest
```

The end-to-end tests make tiny real video files with ffmpeg, so ffmpeg must be installed. Every push to `main` runs the tests, then runs them again inside the built Docker image before publishing it.

To refresh the screenshots in this README:

```bash
pip install playwright cairocffi && playwright install chromium
python scripts/screenshots.py
```

## Credits

Created and maintained by [@WebDevHero2010](https://github.com/WebDevHero2010).

## License

[MIT](LICENSE)

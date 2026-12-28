<p align="center"><img src="nativarr/static/icon.svg" width="80" alt="Nativarr"></p>

<h1 align="center">Nativarr</h1>

<p align="center">Make every file in your Plex library direct play on your devices, use less disk space, and keep names tidy.</p>

<p align="center"><img src="docs/screenshots/overview.png" width="900" alt="Nativarr's Overview page: files Plex recently transcoded with one-click fixes, library totals, and the findings that cause transcoding"></p>

---

Nativarr is a free, open-source, self-hosted app (MIT license) that runs in Docker on your NAS or any computer. It:

- **Checks every movie and episode against your playback device** (NVIDIA Shield TV built in) and tells you which files will make Plex transcode, and why. The Library's **Needs** column says what each file needs (*Fix level*, *Re-encode*, *Convert*, *Needs a look*) with a one-click button, and **Do what's needed** handles a whole selection. Switch to **Shows & movies** to see each series on one row with what its episodes need, and queue a whole show in one click.
- **Shrinks files to HEVC** in a background queue, using your GPU when there is one (Intel Quick Sync, AMD or NVIDIA), and only keeps the result if it's verified, actually smaller, and passes a **picture quality check** against the original.
- **Fixes files that would transcode even though they don't need shrinking.** For HEVC files labeled with a higher level than the Shield supports (common with some encoders), **Fix playback** rewrites the label in seconds without re-encoding, when the video provably fits. Files with a real problem (AV1, 4:4:4 color, 12-bit) are re-encoded to plain HEVC, kept as long as they're at most 15% bigger.
- **Finds and repairs files the Shield refuses to play.** A deep check reads the video's internal headers to catch problems the normal scan can't see. **Repair** rebuilds those headers in minutes without re-encoding, and **Make test clip** lets you try a fix on your TV first.
- **Watches real playback.** Every 30 seconds it reads Plex's Now Playing list and keeps a history of recent plays per player and user. Anything Plex actually transcoded shows up under **Recently transcoded** on the Overview (with a badge on the tab), along with the reason and a Fix button, until it direct plays. The Overview also shows what the Plex server itself is busy with (library scans, intro and credits detection, media analysis) with live progress.
- **Catches new downloads.** New files are checked within minutes, or right away when Sonarr or Radarr say they imported something. Turn on **Fix new files on their own** to have lossless fixes applied before you ever press Play.
- **Renames files the Plex way**, using Plex's own match (or the file name if Plex isn't connected). You approve every rename, subtitles move with the video, and renames can be undone one at a time or a whole batch at once. Plex rescans only the folders that changed.
- **Can hand conversions to a faster PC.** A remote worker (a Windows app, or Docker on Linux) converts on that computer's graphics card and sends the result back. The NAS still checks every file before it replaces anything.
- **Suits the encode to the picture.** From Plex's genres and year (or the library and file names), it tells **digital animation** (x265's animation tuning and a smaller file), **classic hand-drawn animation shot on film** (grain tuning, so the grain over the drawings isn't smeared) and **live action** apart. Set a library or a single file by hand when it guesses wrong. **3D** side-by-side and over-under files keep their shape and 3D flag; 3D Blu-ray rips (MVC) are left alone, since HEVC can't keep their second view.
- **Asks you when it isn't sure.** Conversions the picture check couldn't settle go to the **Review** page with a grade for each sample, screenshots, a plain-language reason (including "likely a false alarm" when the frames just didn't line up), and **Watch in VLC**, which plays the new file and then the original from the flagged moment. **Notifications** (Discord, ntfy push to your phone, or email) tell you when something needs you, fails, or the queue is done.
- **Helps you deal with unreadable files** (usually interrupted downloads): it explains the problem in plain language and lets you ignore or delete them.

Developed and tested on a Synology DS918+ with an NVIDIA Shield TV Pro (2019).

> Nativarr is not affiliated with or endorsed by Plex, Inc., NVIDIA or Synology.

## Screenshots

The screenshots use a demo library of invented titles with generated artwork.

| | |
|---|---|
| **Library:** what every file needs, why, and a button to do it<br><img src="docs/screenshots/library.png" alt="Library page filtered to files that need something: a mislabeled episode needing a level fix, AV1 and 10-bit H.264 files needing a re-encode, and files that would save space as HEVC"> | **File details:** media info, findings and the deep check<br><img src="docs/screenshots/details.png" alt="File details with a Blu-ray style 4K warning, deep check results and Repair and Make test clip buttons"> |
| **Convert:** the queue, with before and after sizes<br><img src="docs/screenshots/convert.png" alt="Convert page showing a remote worker converting a movie at 42 percent, queued files and finished files with before and after sizes"> | **Playback:** how Plex really streamed each recent play<br><img src="docs/screenshots/playback.png" alt="Playback page listing recent plays with player, user and whether video and audio were direct played or transcoded"> |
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
| ASS/SSA styled subtitles | OK | Plex on the Shield draws them itself (confirmed with subtitles on) |
| Very high bitrate | Warning | May buffer, especially over Wi-Fi |
| AVI or MPEG-TS container, older codecs, interlaced video | Info | Plays, but remuxing or converting is recommended |
| H.264 and older codecs | Info | Space-saving candidate for HEVC (files that are already very efficiently compressed are left alone) |
| Blu-ray style 4K stream (frame delimiters, repeated headers) *(deep check)* | Warning | In testing, 4K files like this didn't direct play on a Shield until repaired. Make a test clip first |
| HEVC High tier *(deep check)* | Info | Direct plays on the Shield once the level is 5.1 or lower; some other players refuse it |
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
4. **Quality check, before the encode:** following the approach of [ab-av1](https://github.com/alexheretic/ab-av1), Nativarr first cuts three 8-second clips (from 20%, 50% and 80% of the way through), encodes each clip with the settings the full file would get, and scores it against its own source clip using VMAF, Netflix's measure of how different video looks to people (the Docker image and the Windows worker include it; other installs fall back to SSIM). Both sides come from the same clip, so there are no frames to line up. With HandBrake, the reference is the clip run through HandBrake's own filters and saved losslessly, so deinterlacing isn't counted as damage. If a clip scores below the threshold (VMAF 85 by default; 93+ looks identical), it's tried again at a better quality, a few steps at most, and the full file uses the lowest setting at which every clip passed. If no setting passes, the original is kept, within minutes rather than after a full encode, and **Convert anyway** is offered. The timeline shows each clip's score, with a **Copy details** button. You can switch the check to report-only or off in Settings.
5. Only then is the original replaced, atomically, in the same folder. Set a **backup folder** in Settings (**Suggest one** picks a hidden folder next to your libraries) to keep originals: on the same disk the original is moved there instantly with a hard link instead of copied, and backups are deleted after 14 days (adjustable).

**Telecined film** (NTSC DVDs and US TV masters of movies and cartoons: 24 fps film stored as 29.97 fps interlaced video with a 3:2 field pattern) is found with ffmpeg's field detector and gets its original 23.976 film frames back (field matching and decimation), so motion is smooth, drawings stay clean and there are a fifth fewer frames to store. Real interlaced video is deinterlaced at its own frame rate instead. The timeline says which it found ("Telecined film: 40% of the sampled frames repeat a field…"). Everything else (23.976 Blu-rays, 25 fps PAL, progressive video) is left as it is.

Before an encode starts, Nativarr checks there's room for the new file on every disk it writes to (the cache, the media folder, and a worker's own disk), keeping 5 GB free by default, so a full disk fails right away instead of at 90%.

Conversions run during the hours you choose (1–7 AM by default). The Convert page shows progress, speed and time left. A conversion freezes while someone is watching Plex, or when you click **Pause**, and carries on from the same point afterwards. If the container restarts, an unfinished conversion starts over.

**Every job has a timeline.** Click a job on the Convert page to see each step with its time: queued, sent to a worker, encoding attempts and any ffmpeg errors, the checks and quality scores, the swap, and what Plex was told. **Settings → Recent log** shows Nativarr's own log, and you can download it to attach to a bug report.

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

## New downloads

Nativarr looks for new or changed files every 10 minutes (adjustable in **Settings → New downloads**). This light check only looks at new or changed files, and it skips any file that changed in the last 2 minutes, since it may still be copying. On a NAS whose disks go to sleep, set a long interval or 0 and let Sonarr and Radarr tell Nativarr instead:

1. In Sonarr or Radarr, open **Settings → Connect → + → Webhook**.
2. Tick **On Import** and **On Upgrade**, choose method **POST**, and enter the URL shown in Nativarr's settings: `http://<nas-ip>:8484/api/hooks/new-files`. If you set a Nativarr password, enter it as the username and password there too.
3. Click **Test**. Nativarr answers, and each import afterwards triggers a check about 2 minutes later.

**Fix new files on their own** decides what happens next: **Off** (just show what each file needs), **Lossless fixes only** (level fixes, which take seconds and change nothing else), or **Everything they need** (also re-encodes and conversions, which follow the conversion schedule). Automatic jobs are marked "automatic (new file)" on the Convert page.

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

## Remote workers

A NAS like the DS918+ converts slowly. A remote worker lets a PC with a good graphics card do the converting instead. The worker reads each file over the network share, converts it on its own GPU, and writes the result next to the original. **The NAS still checks every result** (HEVC video, same length, same audio and subtitle tracks, smaller than the original). Only then does it swap the file in and refresh Plex. While someone is watching Plex, workers pause just as the NAS does.

<img src="docs/screenshots/workers.png" width="900" alt="Convert page with a Remote workers card: a laptop with an RTX 4060 converting a movie at 42 percent, plus the address and token used to connect a new worker">

How it behaves:

- Workers take **conversions** only. Repairs are quick copies, so the NAS does them itself.
- While a worker is online, the NAS leaves conversions to it. To have both convert at once, tick **Keep converting here too** on the Convert page.
- Workers convert during the same hours as the NAS by default. **Settings → When remote workers may convert** lets them run any time, or in their own hours (a laptop overnight, say).
- When a worker is older than the NAS, its card shows **Update available** with a link to the new Setup.
- Each job is lent to a worker for 10 minutes at a time and renewed while the worker reports progress. If the worker disappears (laptop closed, Wi-Fi dropped), the job goes back in the queue. Closing the worker app hands its job back right away.
- Pause or remove a worker from the Convert page. **Pause** and **Cancel** on the NAS reach the worker within a few seconds.
- The worker never picks files: the NAS hands out jobs only from your libraries, and decides where the result goes.

### Windows app

Works with NVIDIA (NVENC), AMD (AMF) and Intel (Quick Sync) graphics, and falls back to software x265 without one. [HandBrake](https://handbrake.fr) and ffmpeg are included. HandBrake encodes the video: it checks every frame for combing and deinterlaces only the frames that need it, which matters for TV masters and older Blu-rays (VC-1, MPEG-2). The original's audio, subtitles, fonts and chapters are then copied back untouched with ffmpeg. You can switch to "ffmpeg only" in the worker's settings. Any worker with HandBrakeCLI installed uses it the same way.

1. On the PC, install the latest graphics driver, and check that the media share opens in File Explorer without asking for a password (for example `\\192.168.1.81\Plex`). Tick **Remember my credentials** if Windows asks.
2. Download **Nativarr-Worker-Setup.exe** from the [latest release](https://github.com/WebDevHero2010/nativarr/releases/latest) and run it. It installs for your Windows user only (no admin needed) into `%LOCALAPPDATA%\Programs\Nativarr Worker`, adds a Start menu entry, and can start the worker when you sign in. You can uninstall it from **Settings → Apps**: the uninstaller asks whether to **also delete your settings, logs and temporary files** (unticked keeps them for a reinstall). **From 0.9.0 on, the worker updates itself** to match the NAS: when the NAS is newer, it downloads that release's Setup, checks it against the release's SHA-256 checksum, waits until it isn't converting, installs it silently and starts again with your settings. Turn that off in the worker's settings, or use **Check for updates** in its menu. Before 0.9.0, upgrade by running the newer Setup yourself. If Windows shows **Windows protected your PC**, click **More info** → **Run anyway**. The app isn't code-signed, which is why that warning appears. (The release also has a portable `.zip` for people who'd rather not install; keep that folder somewhere permanent.)
3. In Nativarr, open **Convert → Remote workers → Add a worker**. Copy the **address** and the **token** into the worker's settings window.
4. Set **Same folder on this PC** to the share that holds your libraries (for example `\\192.168.1.81\Plex` when the NAS's `/volume1/Plex` is mounted as `/media`). Click **Test connection**. It should say it found all your libraries. Then click **Save**.

The worker lives in the taskbar's notification area (click the **^** arrow). Its icon is green when ready or converting, amber when paused, and red when something needs attention. Right-click it for **Pause converting**, **Settings**, **Check for updates** and the log. It keeps the PC awake only while converting, can pause on battery, and runs at low priority so the PC stays usable. Settings and the log are in `%APPDATA%\Nativarr Worker`. The temporary folder needs free space about the size of the movie being converted.

### Docker worker (Linux)

Run the same image on the other machine with `NATIVARR_MODE=worker`. Mount the media share at the same path the NAS uses (`/media`), or map it with `NATIVARR_PATH_MAP`:

```yaml
services:
  nativarr-worker:
    image: ghcr.io/webdevhero2010/nativarr:latest
    container_name: nativarr-worker
    restart: unless-stopped
    environment:
      - NATIVARR_MODE=worker
      - NATIVARR_SERVER=http://192.168.1.81:8484
      - NATIVARR_WORKER_TOKEN=paste-the-token-here
      - NATIVARR_WORKER_NAME=Basement PC
      # - NATIVARR_PATH_MAP=/media=/mnt/plex   # NAS path=path in this container, if they differ
    volumes:
      - ./worker-config:/config
      - ./worker-cache:/cache                  # temporary files; needs free space
      - /mnt/plex:/media                       # the NAS media share, mounted on this machine
    devices:
      - /dev/dri:/dev/dri                      # Intel/AMD GPU; for NVIDIA use the deploy block above
```

`http://<worker-ip>:8484/status` shows what the worker is doing.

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
- **Discord, an ntfy server or your mail server**, only if you set up notifications, to send the messages you chose. The Discord webhook and the mail password are never shown again in the web page.
- **Your remote workers**, if you add any. They sign in with the worker token from the Convert page; anyone with that token can send files for Nativarr to check and swap in, so keep it private and click **New token** if it leaks.
- **GitHub**, from the Windows worker, only when the NAS has a newer version than the worker: to download that release's Setup and its checksum (turn off **Install updates automatically** in the worker's settings to stop this).
- **GitHub**, every 6 hours, to read the latest version number from this repository. Nothing about you or your library is sent. Turn it off with **Settings → Check GitHub for new versions**.

## Upgrading from Directarr

This project was called **Directarr** before version 0.3.0. To upgrade, change the image line in your compose file to `ghcr.io/webdevhero2010/nativarr:latest` and start the project again. Your existing `/config` folder works as it is: settings, scan results and posters carry over, and old `DIRECTARR_` environment variables are still read. You can rename the host folders to `nativarr` too, but you don't need to.

## Roadmap

- More device profiles (Apple TV 4K, Roku, Fire TV, Chromecast with Google TV, phones and browsers), with a "works on all my devices" mode
- Quick fixes without a full re-encode: add an AC3 track next to DTS/TrueHD, convert PGS subtitles to SRT for players that can't show them, remux AVI to MKV
- Duplicate finder
- Remove unwanted audio and subtitle tracks without re-encoding
- Per-worker limits; a Mac worker using Apple's hardware encoder
- Stats page: space saved over time, fixes applied, transcodes avoided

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

Built on free, open-source tools: [FFmpeg](https://ffmpeg.org) (Jellyfin's build in the Docker image), [HandBrake](https://handbrake.fr), [MKVToolNix](https://mkvtoolnix.download) (for MKV tracks ffmpeg can't copy, such as WebVTT subtitles), [VMAF](https://github.com/Netflix/vmaf), and the approach of [ab-av1](https://github.com/alexheretic/ab-av1) for the clip test.

## License

[MIT](LICENSE)

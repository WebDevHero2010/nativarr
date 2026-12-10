<p align="center"><img src="nativarr/static/icon.svg" width="80" alt="Nativarr"></p>

<h1 align="center">Nativarr</h1>

<p align="center">Make every file in your Plex library direct play on your devices, use less disk space, and keep names tidy.</p>

---

Nativarr is a free, open-source, self-hosted app (MIT license) that runs in Docker on your NAS or any computer. It:

- **Scans your movie and TV folders** and checks each file against your playback device (NVIDIA Shield TV built in). It tells you which files will make Plex transcode, and why.
- **Finds space to reclaim.** It estimates how much each H.264, MPEG-4, MPEG-2 or VC-1 file would shrink as HEVC, then converts them in a background queue using Intel Quick Sync where available.
- **Finds and repairs files the Shield refuses to play.** A deep check reads each 4K file's video headers to catch problems the normal scan can't see, such as stream headers that don't match the video, High tier HEVC or hidden Dolby Vision layers. **Repair** rebuilds the headers in minutes without re-encoding, and **Make test clip** lets you try a fix on your TV first.
- **Helps you deal with unreadable files.** Files ffmpeg can't open (usually interrupted downloads) are listed with a plain-language reason. You can **ignore** them (left out of reports, counts and scans) or **delete** them. When the shared folder has Synology's Recycle Bin turned on, deleted files go there so they can be restored.
- **Watches real playback.** Every 30 seconds Nativarr looks at Plex's Now Playing list and flags any file that Plex actually transcoded, and on which player. A later direct play clears the flag. The **Playback** page lists recent plays with the player, user and whether video and audio were direct played, direct streamed or transcoded.
- **Renames files the Plex way**, using Plex's own match (or the file name if Plex isn't connected). You approve every rename, subtitles move with the video, and every rename can be undone.

> Nativarr is not affiliated with or endorsed by Plex, Inc. or NVIDIA.

## What it checks (NVIDIA Shield profile)

| Finding | Severity | Why |
|---|---|---|
| AV1 video | Transcode | The Shield has no AV1 hardware decoder |
| 10-bit H.264 (Hi10P) | Transcode | No hardware decoding |
| Dolby Vision profile other than 5, 7 or 8 | Transcode | Not supported |
| Dolby Vision profile 7 | Info | Plays, but only as HDR10 |
| No playable audio track | Transcode | |
| ASS/SSA styled subtitles | Warning | May be burned in, which forces a transcode |
| Very high bitrate | Warning | May buffer over Wi-Fi |
| AVI or MPEG-TS container, legacy codecs | Info | Remux or convert recommended |
| H.264 and older codecs | Info | Space-saving candidate for HEVC |
| Stream headers stored in the file don't match the video *(deep check)* | Warning | The Shield's player refuses to start; fixed by **Repair** |
| HEVC High tier *(deep check)* | Warning | Some players refuse it |
| Hidden Dolby Vision layers in a file labeled HDR10 *(deep check)* | Warning | Can break playback outside Dolby Vision mode |
| Blu-ray style 4K stream (frame delimiters, repeated headers) *(deep check)* | Warning | Several such files failed to direct play on a Shield until repaired; test with a clip first |
| Plex transcoded this file during real playback *(live playback check)* | Transcode | Seen on the Now Playing list; proof the file or the player needs attention |

Profiles are plain JSON. Copy `nativarr/profiles/nvidia_shield_2019.json` into `/config/profiles/`, change the `id` and `name`, and edit it to add your own device.

## How converting works and what keeps your files safe

1. Each queued file is encoded to HEVC into the cache folder. All audio, subtitle and chapter tracks are copied unchanged.
2. The new file is checked: it must be readable, contain HEVC video, have the same length (within 1%), and keep every audio and subtitle track.
3. It must be at least 20% smaller (adjustable). If not, the original is kept and Nativarr stops suggesting that file.
4. Only then is the original replaced, atomically, in the same folder. Set a **backup folder** if you want to keep originals.

The queue only runs during the hours you choose (1–7 AM by default). It pauses the encode while someone is watching Plex, and it resumes where it left off.

**Encoders:** Nativarr runs a tiny test encode at startup and uses the fastest one that works: NVIDIA NVENC, then VAAPI (Intel or AMD graphics), then Intel Quick Sync (QSV), then software x265. The image includes Jellyfin's open-source ffmpeg build, which bundles the Intel and AMD drivers. See [Hardware encoding](#hardware-encoding) for setup.

## Install on a Synology NAS (DS918+ and other Intel Plus models)

You'll need DSM 7.2 or later with **Container Manager** installed.

1. **Make the folders.** In File Station, create `docker/nativarr/config` and `docker/nativarr/cache` under your `docker` shared folder. The cache needs free space roughly the size of your largest movie.
2. **Find your user ID.** Nativarr should run as your DSM user so the files it writes belong to you. Over SSH, run `id yourusername`, which prints something like `uid=1026 gid=100`. If you don't use SSH, `1026` / `100` is the usual first admin account on DSM 7.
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

   Change `/volume1/video` to the shared folder that holds your movies and TV shows.
4. **Open Nativarr** at `http://YOUR-NAS-IP:8484`.
5. **Settings → Libraries:** click **Add folder** and pick your movies folder (for example `/media/Movies`) and TV folder (`/media/TV Shows`). Choose the right type for each and save.
6. **Optional, recommended: connect Plex.** Enter `http://YOUR-NAS-IP:32400` and your [Plex token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/). Plex on Synology sees your files at `/volume1/video/...` while Nativarr sees `/media/...`, so add a path mapping from `/volume1/video` to `/media`. If you're not sure about the mapping, click **Check file matching**: Nativarr compares file names on both sides and suggests the right one. Click **Test connection**, then **Import from Plex** to link each library to its Plex section.
7. Go to **Overview → Scan library**.

**Quick Sync check:** the Convert page shows the encoders that work. If it only lists `libx265`, the container can't reach the GPU. Make sure the `devices` lines are in the compose file. If the problem remains, run `ls -l /dev/dri` over SSH and confirm that `renderD128` exists. Nativarr adds itself to that device's group automatically.

## Updating

Nativarr shows its version next to its name, and changes it to **Update available** when a newer version is published. To update on Synology:

1. In Container Manager, open **Project → nativarr** and click **Stop**.
2. Click **Action → Clean**. This removes the old container only; your settings and scan results stay in `/config`.
3. On the **Image** tab, select `ghcr.io/webdevhero2010/nativarr:latest` and click **Delete**.
4. Back on the project, click **Build**, then **Start**. The newest image is downloaded.

Other Docker hosts: `docker compose pull && docker compose up -d`.

## Upgrading from Directarr

This project was called **Directarr** before version 0.3.0. To upgrade, change the image line in your compose file to `ghcr.io/webdevhero2010/nativarr:latest` and start the project again. Your existing `/config` folder works as it is: settings, scan results and posters carry over, and old `DIRECTARR_` environment variables are still read. You can rename the host folders to `nativarr` too, but you don't need to.

## Hardware encoding

| Hardware | Encoder | What to add to the compose file |
|---|---|---|
| Intel graphics: most Celeron J/N Synology models, NUCs, Intel desktops | VAAPI or QSV | `devices: ["/dev/dri:/dev/dri"]` |
| AMD Radeon graphics or Ryzen APU (with built-in Radeon graphics) | VAAPI | `devices: ["/dev/dri:/dev/dri"]` |
| NVIDIA GeForce, Quadro or RTX (GTX 950 / 1050 or newer for HEVC) | NVENC | The NVIDIA settings below |
| No GPU: AMD Ryzen Synology (DS923+, DS1522+), Atom C, Xeon D, Raspberry Pi, Docker on a Mac | Software x265 | Nothing, but it's slow. Scanning and renaming are unaffected |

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

To see what was found, open the **Convert** page. It lists the hardware in use, for example "AMD GPU (VAAPI, /dev/dri/renderD128)" or "NVIDIA GPU (NVENC)".

## Other systems

Any Docker host works the same way: Linux, Windows (Docker Desktop), macOS (Docker Desktop, software encoding only), Unraid, TrueNAS or QNAP. Use the compose file in this repo and change the volume paths.

Running without Docker (for development):

```bash
pip install -r requirements.txt   # also needs ffmpeg and ffprobe on your PATH (or set NATIVARR_FFMPEG / NATIVARR_FFPROBE)
NATIVARR_CONFIG_DIR=./data/config NATIVARR_CACHE_DIR=./data/cache python -m nativarr
```

## Settings by environment variable

| Variable | Default | Purpose |
|---|---|---|
| `PUID` / `PGID` | `0` | User and group to run as |
| `NATIVARR_PORT` | `8484` | Web port |
| `NATIVARR_USERNAME` / `NATIVARR_PASSWORD` | not set | Turns on a login prompt for the web page. Recommended if anyone else is on your network, since Nativarr can rename and replace files |
| `NATIVARR_CONFIG_DIR` / `NATIVARR_CACHE_DIR` | `/config`, `/cache` | Data folders |
| `NATIVARR_LOG_LEVEL` | `INFO` | `DEBUG` for more detail |

Everything else is set on the Settings page and saved to `/config/settings.json`.

## Roadmap

- More device profiles (Apple TV 4K, Roku, Fire TV, Chromecast with Google TV, phones and browsers), with a "works on all my devices" mode
- Quick fixes without a full re-encode: add an AC3 track next to DTS/TrueHD, convert ASS/PGS subtitles to SRT, remux AVI to MKV
- Remove unwanted audio and subtitle languages
- Duplicate finder and corrupt-file health check
- Remote worker, so a faster PC can do the encoding over the network
- Notifications (Discord, Apprise)

## Contributing

Issues and pull requests are welcome. Run the tests with:

```bash
pip install -r requirements.txt pytest
pytest
```

The end-to-end tests make tiny real video files with ffmpeg, so ffmpeg must be installed.

## Credits

Created and maintained by [@WebDevHero2010](https://github.com/WebDevHero2010).

## License

[MIT](LICENSE)

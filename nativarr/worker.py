"""Remote worker: converts videos for a Nativarr server on another computer.

The same code runs in the Windows app (nativarr/winapp.py) and in Docker (NATIVARR_MODE=worker).
It asks the server for a job, reads the original over the network share, encodes on this machine's GPU
into a local temp folder, copies the result next to the original, and lets the server check it and swap it in.

Run from a shell:  python -m nativarr.worker --server http://192.168.1.81:8484 --token ... --map /media=/media
"""
from __future__ import annotations

import argparse
import base64
import glob
import json
import logging
import os
import re
import platform
import shutil
import socket
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

from . import __version__, cliptest, config, converter, handbrake, probe, telecine

log = logging.getLogger("nativarr.worker")

REPORT_EVERY = 5.0        # seconds between progress reports (each one renews the job's lease)
IDLE_WAIT = 30.0          # seconds between asks when there's nothing to do
PAUSE_POLL = 10.0         # seconds between checks while paused
HANDBRAKE_SILENCE = 600   # seconds without any HandBrake output before it's treated as stuck
COPY_CHUNK = 8 * 1024 * 1024
ENCODE_SHARE = 95.0       # the progress bar's first 95% is encoding, the rest copying to the NAS


# ---------------------------------------------------------------- settings

@dataclass
class Mapping:
    nas: str      # folder as the server sees it, e.g. /media
    local: str    # same folder on this computer, e.g. \\192.168.1.81\Plex


@dataclass
class WorkerConfig:
    server: str = ""
    token: str = ""
    name: str = field(default_factory=lambda: socket.gethostname() or "Worker")
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    mappings: list[Mapping] = field(default_factory=list)
    encoder: str = "auto"
    engine: str = "auto"          # auto: HandBrake when it's installed (bundled in the Windows app), else ffmpeg
    temp_dir: str = ""            # empty: a folder in the user's temp directory
    pause_on_battery: bool = True
    start_with_windows: bool = True
    auto_update: bool = True      # Windows app: install the NAS's version by itself when it's newer

    @classmethod
    def load(cls, path: Path) -> "WorkerConfig":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        data["mappings"] = [Mapping(**m) for m in data.get("mappings") or []]
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def temp_folder(self) -> Path:
        import tempfile
        return Path(self.temp_dir) if self.temp_dir else Path(tempfile.gettempdir()) / "Nativarr Worker"


def to_local(nas_path: str, mappings: list[Mapping]) -> str | None:
    """Turn a path on the server (/media/Movies/x.mkv) into the same file here (\\\\nas\\Plex\\Movies\\x.mkv)."""
    for m in sorted(mappings, key=lambda m: len(m.nas), reverse=True):
        prefix = m.nas.rstrip("/")
        if nas_path == prefix or nas_path.startswith(prefix + "/"):
            rest = [p for p in nas_path[len(prefix):].split("/") if p]
            local = m.local.rstrip("/\\")
            if not rest:
                return local
            sep = "\\" if "\\" in local or (os.name == "nt" and not local.startswith("/")) else "/"
            return local + sep + sep.join(rest)
    return None


# ---------------------------------------------------------------- server connection

class ServerError(Exception):
    pass


class Server:
    def __init__(self, cfg: WorkerConfig, client: httpx.Client | None = None):
        self.cfg = cfg
        base = cfg.server.strip().rstrip("/")
        if base and "://" not in base:
            base = "http://" + base
        self.client = client or httpx.Client(base_url=base, timeout=httpx.Timeout(30, read=600))
        self.headers = {"Authorization": f"Bearer {cfg.token.strip()}"}

    def call(self, route: str, **data: Any) -> dict[str, Any]:
        data.setdefault("worker_id", self.cfg.id)
        try:
            r = self.client.post(f"/api/worker/{route}", json=data, headers=self.headers)
        except httpx.HTTPError as e:
            raise ServerError(f"Can't reach Nativarr at {self.cfg.server}: {e.__class__.__name__}") from e
        if r.status_code == 401:
            raise ServerError("The worker token is wrong. Copy it again from the Workers page in Nativarr.")
        if r.status_code == 404:
            raise ServerError("That address answered, but it isn't Nativarr 0.6 or newer.")
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except ValueError:
                detail = r.text[:200]
            raise ServerError(str(detail or f"Error {r.status_code}"))
        return r.json()


# ---------------------------------------------------------------- the worker

def _version(text: str) -> tuple[int, ...]:
    """'0.8.3' -> (0, 8, 3); anything odd -> (0,)."""
    try:
        return tuple(int(x) for x in re.findall(r"\d+", text)[:3]) or (0,)
    except ValueError:
        return (0,)


def gpu_names() -> list[str]:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], capture_output=True,
                             text=True, timeout=10, creationflags=probe.NO_WINDOW).stdout
        return [line.strip() for line in out.splitlines() if line.strip()]
    except (OSError, subprocess.TimeoutExpired):
        return []


class Hooks:
    """What the Windows app plugs in; Docker uses the defaults."""

    def hold_reason(self) -> str | None:      # e.g. "running on battery": pause without asking the server
        return None

    def busy(self, busy: bool) -> None:       # e.g. keep the laptop awake while converting
        pass

    def changed(self, state: dict[str, Any]) -> None:  # e.g. update the tray icon
        pass


class Cancelled(Exception):
    pass


class Worker:
    def __init__(self, cfg: WorkerConfig, hooks: Hooks | None = None, server: Server | None = None):
        self.cfg = cfg
        self.hooks = hooks or Hooks()
        self.server = server or Server(cfg)
        self.stop_event = threading.Event()
        self.local_pause = False   # "Pause" in the tray menu
        self.state: dict[str, Any] = {"status": "starting", "detail": "Starting…", "job": None, "progress": None}
        self.settings = config.Settings(encoder=cfg.encoder if cfg.encoder in converter.ENCODER_ORDER else "auto")
        self.encoders: list[str] = []
        self.hardware: list[str] = []
        self.hb: str | None = None   # HandBrakeCLI, when it's used
        self._paused_now = False     # while ffmpeg/HandBrake is frozen on purpose
        self.server_version = "0"

    # -- state shown in the tray / logs
    def _set(self, status: str, detail: str, **extra: Any) -> None:
        changed = (status, detail) != (self.state["status"], self.state["detail"])
        self.state.update(status=status, detail=detail, **extra)
        if changed:
            log.info("%s: %s", status, detail)
        self.hooks.changed(dict(self.state))

    def stop(self) -> None:
        self.stop_event.set()

    def detect(self) -> None:
        self._set("starting", "Testing this computer's video encoders…")
        self.encoders = converter.detect_encoders(self.settings)
        names = gpu_names() if "hevc_nvenc" in self.encoders else []
        self.hardware = ([f"{n} (NVENC)" for n in names] or list(converter.state.get("hardware") or []))
        if not self.hardware:
            self.hardware = [f"{platform.processor() or 'CPU'} (software x265)"]
        if self.cfg.engine != "ffmpeg":
            self.hb = handbrake.find()
            if self.hb:
                self.hardware.append(f"HandBrake {handbrake.version(self.hb) or ''}".strip())
            elif self.cfg.engine == "handbrake":
                log.warning("HandBrake was chosen but HandBrakeCLI wasn't found; using ffmpeg")

    def hello(self) -> dict[str, Any]:
        info = self.server.call("hello", id=self.cfg.id, name=self.cfg.name, version=__version__,
                                platform=f"{platform.system()} {platform.release()}",
                                hardware=self.hardware, encoders=self.encoders)
        self.server_version = str(info.get("server_version") or "0")
        missing = [p for p in info.get("libraries", []) if not self._exists(to_local(p, self.cfg.mappings))]
        if missing:
            where = to_local(missing[0], self.cfg.mappings)
            hint = (f"can't open {where}" if where else
                    f"no folder on this computer is set for {missing[0]}")
            log.warning("Library folder check: %s", hint)
            self.state["warning"] = f"Library {missing[0]}: {hint}. Check the folder settings."
        else:
            self.state.pop("warning", None)
        return info

    @staticmethod
    def _exists(path: str | None) -> bool:
        return bool(path) and os.path.isdir(path)  # type: ignore[arg-type]

    def run(self) -> None:
        """Main loop: connect, then keep asking for work until stopped."""
        try:
            self.detect()
        except Exception as e:  # keep going with software encoding
            log.exception("Encoder detection failed: %s", e)
        connected = False
        backoff = 5.0
        while not self.stop_event.is_set():
            try:
                if not connected:
                    self._set("connecting", f"Connecting to {self.cfg.server}…")
                    self.hello()
                    connected = True
                    backoff = 5.0
                reason = self._local_hold()
                if reason:
                    self._set("paused", reason, job=None, progress=None)
                    self.stop_event.wait(10)
                    continue
                answer = self.server.call("claim")
                job = answer.get("job")
                if not job:
                    self._set("idle", answer.get("reason") or "Waiting for work", job=None, progress=None)
                    self.stop_event.wait(IDLE_WAIT)
                    continue
                self.hooks.busy(True)
                try:
                    self.run_job(job)
                finally:
                    self.hooks.busy(False)
                    self.state.update(job=None, progress=None)
            except ServerError as e:
                connected = False  # say hello again next time (also re-registers a removed worker)
                self._set("error", str(e), job=None, progress=None)
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, 30)  # come back quickly after the NAS restarts
            except Exception as e:  # never die; report and try again later
                log.exception("Worker loop error")
                self._set("error", f"Unexpected error: {e}", job=None, progress=None)
                self.stop_event.wait(30)
        self._set("stopped", "Stopped")

    def _local_hold(self) -> str | None:
        if self.local_pause:
            return "Paused on this computer"
        return self.hooks.hold_reason()

    # -- one job
    def run_job(self, job: dict[str, Any]) -> None:
        jid = int(job["id"])
        name = os.path.basename(job["path"])
        self._set("working", f"Starting {name}", job=name, progress=0.0)
        src = to_local(job["path"], self.cfg.mappings)
        if not src:
            return self._fail(jid, f"No folder on this computer is set for {os.path.dirname(job['path'])}. "
                                   "Add it in the worker's folder settings.")
        if not os.path.exists(src):
            return self._fail(jid, f"This computer can't open {src}. Check that the share is reachable "
                                   "and the folder settings are right.")
        try:
            info = probe.probe(src)
        except probe.ProbeError as e:
            return self._fail(jid, f"Couldn't read the file: {e}")

        settings = self.settings.model_copy(update={"quality": int(job.get("quality") or self.settings.quality)})
        encoder = converter.choose_encoder(settings)
        temp = self.cfg.temp_folder()
        temp.mkdir(parents=True, exist_ok=True)
        try:
            free = shutil.disk_usage(str(temp)).free
        except OSError:
            free = None
        need = int(os.path.getsize(src) * 0.8) + int(job.get("min_free_gb") or 0) * 1024**3
        if free is not None and free < need:
            return self._fail(jid, f"Not enough free space on this computer for the encode ({temp}): "
                                   f"{free / 1e9:.1f} GB free, about {need / 1e9:.1f} GB needed")
        ext = converter.output_ext(src)
        tmp = temp / f"job-{jid}{ext}"
        need = int(info.get("size") or os.path.getsize(src))
        free = shutil.disk_usage(temp).free
        if free < need:
            return self._fail(jid, f"Not enough free space for the temporary file in {temp} "
                                   f"(needs about {need / 1e9:.1f} GB, {free / 1e9:.1f} GB free)")
        staged = os.path.join(os.path.dirname(src), job["staged_name"])
        video_only = temp / f"job-{jid}.video.mkv"
        used = encoder
        deint = (0, 0)
        try:
            err = "ffmpeg failed"
            ok = False
            fix = job.get("kind") == "fix"
            send_video = False
            clip = None  # the clip test's result, when the settings were tested on short clips first
            ct = {**(job.get("clip_test") or {}), "tune": job.get("tune")} if job.get("clip_test") else {}  # 0.8.5+ NAS
            # Telecined film (NTSC DVDs, US TV masters) gets its film frames back with ffmpeg; other interlaced
            # video is deinterlaced (HandBrake's decomb, or ffmpeg's without HandBrake).
            vf, use_hb = None, bool(self.hb)
            self._fields = None  # this job's field check, to compare with what HandBrake finds
            if not fix and telecine.candidate(info):
                with self._heartbeat(jid, 0, "Checking the fields for telecined film", encoder):
                    tc = telecine.check_source(converter.FFMPEG, src, info)
                self._fields = tc
                self._note(jid, telecine.note(tc, info))
                vf, use_hb = telecine.plan(info, tc, bool(self.hb))
                if self.hb and not use_hb:
                    self._note(jid, "Encoding with ffmpeg on this computer's GPU for this file, since its film frames "
                                    "are restored with ffmpeg's field matching")
            elif not fix and not self.hb and (info.get("video") or [{}])[0].get("interlaced"):
                vf = telecine.FFMPEG_DEINTERLACE
            elif not fix and not self.hb:
                # No HandBrake, flagged progressive: deinterlace with ffmpeg if the fields say so anyway.
                with self._heartbeat(jid, 0, "Checking the fields for interlacing", encoder):
                    fields = telecine.check_source(converter.FFMPEG, src, info)
                self._fields = fields
                vf, use_hb = telecine.plan(info, fields, False)
                self._note(jid, telecine.nas_progressive_note(fields, vf))
            decomb = True
            if use_hb and telecine.candidate(info) and self._fields is not None \
                    and not (info.get("video") or [{}])[0].get("interlaced"):
                # 0.9.9: a DVD flagged progressive whose fields show no interlacing (What a Nightmare: 0% of 867
                # frames) keeps HandBrake's deinterlacing off too. Its comb detection mistook grain and pencil
                # lines for combing in 32% of the frames and softened them; on a really interlaced disc the field
                # check finds it (You're a Good Man: 100%).
                decomb = telecine.needs_deinterlace(self._fields, info)
                if not decomb:
                    self._note(jid, telecine.progressive_note(self._fields, decomb))
            elif use_hb and not telecine.candidate(info):
                # Progressive sources too: deinterlace only when the fields show interlacing (Moby Dick's VC-1 does;
                # clean digital anime doesn't, and comb detection misreads its fine lines).
                with self._heartbeat(jid, 0, "Checking the fields for interlacing", encoder):
                    fields = telecine.check_source(converter.FFMPEG, src, info)
                self._fields = fields
                decomb = telecine.needs_deinterlace(fields, info)
                self._note(jid, telecine.progressive_note(fields, decomb))
            bitrate = None
            if fix:
                known = (info.get("video") or [{}])[0].get("bitrate")
                with self._heartbeat(jid, 0, "Measuring the original's video bitrate", encoder):
                    measured = known or probe.measure_video_bitrate(src, info)
                if measured:
                    info = {**info, "video": [{**(info.get("video") or [{}])[0], "bitrate": measured},
                                              *(info.get("video") or [])[1:]]}
                bitrate = converter.fix_bitrate(info)
                if bitrate:
                    self._note(jid, f"Playback fix: aiming for about {bitrate / 1e6:.2f} Mbps, close to the original "
                                    f"video's {converter.source_video_bps(info) / 1e6:.2f} Mbps"
                                    + (" (measured from the file)" if measured and not known else "")
                                    + ", so the file stays about the same size")
            ct["vf"], ct["use_hb"], ct["decomb"] = vf, use_hb, decomb
            if ct and ct.get("mode") and ct.get("mode") != "off" and not ct.get("force") and not fix:
                try:
                    clip = self._clip_test(src, jid, encoder, settings, info, ct)
                except cliptest.ClipTestError as e:
                    self._note(jid, f"The clip test couldn't run ({e}); the NAS will check the whole file "
                                    "afterwards instead", "warning")
                if clip and not clip["passed"] and ct.get("mode") == "keep":
                    shots = {}
                    for n, path in (clip.get("pictures") or {}).items():
                        try:
                            with open(path, "rb") as fh:
                                shots[str(n)] = base64.b64encode(fh.read()).decode()
                        except OSError:
                            pass
                    result = self._retry(lambda: self.server.call(
                        "clip-failed", job_id=jid, summary=clip["summary"], pictures=shots,
                        data={k: clip[k] for k in ("method", "tried", "quality", "clips")}))
                    self._set("idle", f"{name}: {result.get('message', 'kept the original')}", progress=None)
                for leftover in glob.glob(os.path.join(str(self.cfg.temp_folder()), f"job-{jid}-clip*.jpg")):
                    try:
                        os.remove(leftover)  # the clip pictures, sent or not needed
                    except OSError:
                        pass
                if clip and not clip["passed"] and ct.get("mode") == "keep":
                    return
                if clip:
                    settings = settings.model_copy(update={"quality": clip["quality"]})
            if use_hb:
                # Nativarr 0.8.3+ puts the original's other tracks back itself (it has the original on its own
                # disk), so only the new video crosses the network.
                send_video = _version(self.server_version) >= (0, 8, 3)
                ok, used, deint = self._with_handbrake(src, video_only, tmp, jid, encoder, settings, info,
                                                       remux_here=not send_video, tune=job.get("tune"),
                                                       stereo_mode=job.get("stereo_mode"), bitrate=bitrate,
                                                       decomb=decomb)
                send_video = send_video and ok
            # Tracks ffmpeg can't copy (WebVTT in MKV): encode only the video; the NAS puts the rest back with
            # MKVToolNix (0.9.5+).
            split = not ok and bool(info.get("needs_mkvmerge")) and _version(self.server_version) >= (0, 9, 5)
            if split:
                send_video = True
            for cmd in ([] if ok else converter.build_commands(src, str(video_only if split else tmp), encoder,
                                                               settings, info, fix, job.get("tune"), vf,
                                                               video_only=split)):
                code, err = self._encode(cmd, jid, info, encoder)
                if code == 0:
                    ok = True
                    break
                log.warning("Attempt failed (%s), trying the next method", (err.splitlines() or [code])[-1])
            if not ok:
                return self._fail(jid, err or "ffmpeg failed")

            old = os.path.getsize(src)
            duration = float(info.get("duration") or 0)
            v = (info.get("video") or [{}])[0]
            old_video = int((v.get("bitrate") or 0) * duration / 8)
            limit = (old * float(job.get("max_growth", 1.15)) if fix
                     else old * (1 - float(job.get("min_savings_percent", 20)) / 100))

            def finished_size() -> int:
                if send_video:  # estimate the finished size: new video + the original's other tracks
                    return os.path.getsize(video_only) + (old - old_video) if old_video else 0  # 0: the NAS decides
                return os.path.getsize(tmp)
            new = finished_size()
            if new > limit and fix and bitrate and use_hb and old_video and duration and video_only.exists():
                # Hardware encoders miss a bitrate target by 10% or more (Beyblade: asked 0.93 Mbps, got 1.04).
                # Try once more, scaled by how far it overshot, aiming a little inside the limit.
                got = os.path.getsize(video_only) * 8 / duration
                allowed = (limit - (old - old_video)) * 8 / duration
                retry = int(allowed * 0.95 * bitrate / got)
                if retry >= 100_000:
                    self._note(jid, f"The fix came out {new / old * 100 - 100:.0f}% larger (the encoder made "
                                    f"{got / 1e6:.2f} Mbps of the {bitrate / 1e6:.2f} asked for), so trying once more "
                                    f"at {retry / 1e6:.2f} Mbps")
                    ok, used, deint = self._with_handbrake(src, video_only, tmp, jid, encoder, settings, info,
                                                           remux_here=not send_video, tune=job.get("tune"),
                                                           stereo_mode=job.get("stereo_mode"), bitrate=retry,
                                                           decomb=decomb)
                    if not ok:
                        return self._fail(jid, "HandBrake failed on the second, lower-bitrate try")
                    bitrate = retry
                    new = finished_size()
            if new > limit:
                result = self._retry(lambda: self.server.call("too-big", job_id=jid, new_size=new))
                self._set("idle", f"{name}: {result.get('message', 'kept the original')}", progress=None)
                return
            if send_video:
                video_staged = os.path.join(os.path.dirname(src), job.get("video_staged_name") or
                                            f".nativarr-job{jid}.video.part.mkv")
                staged = video_staged  # cleaned up on cancel/failure below
                self._copy(video_only, video_staged, jid, used)
            else:
                self._copy(tmp, staged, jid, used)
            self._set("working", f"{name}: the NAS is checking the result", progress=99.9)
            result = self._retry(lambda: self.server.call("complete", job_id=jid, encoder=used,
                                                          deinterlaced=deint[0], frames=deint[1],
                                                          video_only=send_video, clip_checked=bool(clip),
                                                          clip_summary=clip["summary"] if clip else None,
                                                          picture_filter=vf))
            self._set("idle", f"{name}: {result.get('message') or result.get('status')}", progress=None)
            self.state["last"] = {"name": name, "status": result.get("status"), "message": result.get("message")}
            self._remove(str(tmp))  # the NAS has its copy; free the temp space before the next job
        except Cancelled as e:
            self._remove(staged)
            if self.stop_event.is_set():  # we're quitting: hand the job back so it doesn't wait for the lease
                try:
                    self.server.call("release", job_id=jid)
                except ServerError:
                    pass
            self._set("idle", f"{name}: {e}", progress=None)
        except ServerError:
            raise  # the main loop reports it; the server takes the job back when its lease runs out
        except OSError as e:
            self._remove(staged)
            self._fail(jid, f"File error: {e}")
        finally:
            self._remove(str(tmp))
            self._remove(str(video_only))

    def _clip_test(self, src: str, jid: int, encoder: str, settings: config.Settings, info: dict,
                   ct: dict[str, Any]) -> dict[str, Any]:
        """Try the encode settings on short clips first, raising the quality until they pass. With HandBrake,
        or with ffmpeg (and a picture filter such as detelecine) when ct['use_hb'] is False."""
        use_hb = ct.get("use_hb", bool(self.hb)) and bool(self.hb)
        vf = ct.get("vf")
        hb_enc = handbrake.encoder_for(encoder, info)
        used = handbrake.label(hb_enc) if use_hb else encoder
        ten_bit = ((info.get("video") or [{}])[0].get("bit_depth") or 8) > 8
        work = cliptest.workdir_for(self.cfg.temp_folder(), jid)

        def hb_run(cmd: list[str]) -> subprocess.CompletedProcess:
            return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                                  timeout=1800, creationflags=probe.NO_WINDOW)

        def encode(clip: str, out: str, q: int) -> tuple[bool, str, tuple[int, int]]:
            if use_hb:
                r = hb_run(handbrake.video_command(self.hb, clip, out, hb_enc, q, ct.get("tune"),  # type: ignore[arg-type]
                                                   decomb=ct.get("decomb", True)))
                return (r.returncode == 0, (r.stderr.strip().splitlines() or [""])[-1][:300],
                        handbrake.deinterlaced(r.stderr))
            last = "ffmpeg failed"
            for cmd in converter.build_commands(clip, out, encoder, settings.model_copy(update={"quality": q}),
                                                info, False, ct.get("tune"), vf):
                r = hb_run(cmd)
                if r.returncode == 0 and os.path.exists(out):
                    return True, "", (0, 0)
                last = (r.stderr.strip().splitlines() or ["ffmpeg failed"])[-1][:300]
            return False, last, (0, 0)

        def reference(clip: str, out: str) -> bool:
            cmd = (cliptest.handbrake_reference_command(self.hb, clip, out, ten_bit,  # type: ignore[arg-type]
                                                        ct.get("decomb", True)) if use_hb
                   else telecine.reference_command(converter.FFMPEG, clip, out, vf or ""))
            return hb_run(cmd).returncode == 0

        def check() -> None:
            if self.stop_event.is_set():
                raise Cancelled("Worker stopped")

        self._set("working", f"{os.path.basename(src)}: testing short clips", progress=0.0)
        try:
            with self._heartbeat(jid, 0, "Testing the settings on short clips", used):
                ready = self._clips_from_nas(jid, check) if ct.get("nas_cuts") else None
                shots = os.path.join(str(self.cfg.temp_folder()), f"job-{jid}-clip{{n}}.jpg")
                searchable = use_hb or encoder in ("libx265", "hevc_nvenc") or not converter.size_budget(info)
                result = cliptest.run(converter.FFMPEG, src, info, work, settings.quality, float(ct.get("min") or 85),
                                      encode, reference if (use_hb or vf) else None, search=searchable,
                                      note=lambda text: self._note(jid, text),
                                      check=check, clips=ready, pictures=shots)
        except subprocess.TimeoutExpired as e:
            raise cliptest.ClipTestError(f"a clip took too long ({e})") from e
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self._note(jid, result["summary"], "info" if result["passed"] else "warning")
        self._note(jid, result["report"], "detail")
        return result

    def _clips_from_nas(self, jid: int, check: Callable[[], None]) -> list[str] | None:
        """Ask the NAS to cut the clips from its own disk, and wait for them. None: cut them here instead."""
        self._note(jid, "Asking the NAS to cut the clips (it reads the original from its own disk, much faster "
                        "than over the network)")
        while True:
            check()
            try:
                r = self.server.call("clips", job_id=jid)
            except ServerError as e:
                if "took this job back" in str(e):
                    raise Cancelled(str(e)) from e
                log.warning("Asking the NAS for clips failed: %s", e)
                return None
            if r.get("state") == "ready":
                local = [to_local(p, self.cfg.mappings) for p in r.get("clips") or []]
                if local and all(p and os.path.exists(p) for p in local):
                    return local  # type: ignore[return-value]
                self._note(jid, "The NAS cut the clips, but this computer can't open them; cutting them here", "warning")
                return None
            if r.get("state") == "failed":
                self._note(jid, f"The NAS couldn't cut the clips ({r.get('error')}); cutting them here", "warning")
                return None
            time.sleep(REPORT_EVERY)

    def _with_handbrake(self, src: str, video_only: Path, out: Path, jid: int, encoder: str,
                        settings: config.Settings, info: dict, remux_here: bool = True,
                        tune: str | None = None, stereo_mode: str | None = None, bitrate: int | None = None,
                        decomb: bool = True) -> tuple[bool, str, tuple[int, int]]:
        """Encode the video with HandBrake, then put the original's other tracks back with ffmpeg.
        Returns (worked, encoder label, (frames deinterlaced, total frames))."""
        hb_enc = handbrake.encoder_for(encoder, info)
        used = handbrake.label(hb_enc)
        self._note(jid, f"Encoding the video with {used}" + (", deinterlacing any frames that show combing" if decomb else "")
                   + (f", at about {bitrate / 1e6:.1f} Mbps" if bitrate else ""))
        cmd = handbrake.video_command(self.hb, src, str(video_only), hb_enc, settings.quality,  # type: ignore[arg-type]
                                      tune, bitrate, decomb)
        code, err, log_text = self._run_handbrake(cmd, jid, used, info)
        if code != 0 or not video_only.exists():
            self._note(jid, f"HandBrake couldn't encode it ({err}); using ffmpeg instead", "warning")
            return False, encoder, (0, 0)
        deint = handbrake.deinterlaced(log_text)
        if deint[0]:
            self._note(jid, f"HandBrake found combing in {deint[0]:,} of {deint[1]:,} frames and deinterlaced them")
            odd = telecine.disagreement(getattr(self, "_fields", None), info, deint)
            if odd:
                self._note(jid, odd, "warning")
        if not remux_here:
            return True, used, deint  # the NAS puts the other tracks back
        # Older Nativarr on the NAS: put the tracks back here. This reads the whole original again, which can
        # take many minutes on a big file, so keep reporting meanwhile (or the NAS thinks this worker is gone).
        self._set("working", "Putting the original audio and subtitles back", progress=ENCODE_SHARE - 3)
        with self._heartbeat(jid, ENCODE_SHARE - 3, "Putting the original audio and subtitles back", used):
            r = subprocess.run(handbrake.remux_command(converter.FFMPEG, str(video_only), src, str(out),
                                                       stereo_mode),
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                               creationflags=probe.NO_WINDOW)
        self._remove(str(video_only))
        if r.returncode != 0:
            self._note(jid, f"Putting the tracks back failed ({r.stderr.strip()[-300:]}); using ffmpeg instead",
                       "warning")
            return False, encoder, (0, 0)
        return True, used, deint

    @contextmanager
    def _heartbeat(self, jid: int, pct: float, message: str, encoder: str):
        """Keep reporting during a long step that has no progress of its own, so the job's lease stays alive.
        If the NAS takes the job back meanwhile, the step's result is dropped afterwards."""
        stop = threading.Event()
        cancelled: list[str] = []

        def beat():
            while not stop.wait(REPORT_EVERY):
                try:
                    self._report(jid, pct, message, encoder)
                except Cancelled as e:
                    cancelled.append(str(e))
                    return
        t = threading.Thread(target=beat, daemon=True, name="heartbeat")
        t.start()
        try:
            yield
        finally:
            stop.set()
            t.join(timeout=REPORT_EVERY + 5)
        if cancelled:
            raise Cancelled(cancelled[0])

    def _note(self, jid: int, text: str, level: str = "info") -> None:
        """A line for the job's timeline on the NAS."""
        log.info("Job %s: %s", jid, text)
        try:
            self.server.call("progress", job_id=jid, progress=None, message=text, event=text, level=level)
        except ServerError as e:
            log.warning("Couldn't send a timeline note: %s", e)

    def _run_handbrake(self, cmd: list[str], jid: int, used: str, info: dict) -> tuple[int, str, str]:
        import psutil
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", creationflags=probe.NO_WINDOW)
        handle = psutil.Process(proc.pid)
        try:
            handle.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
        except (psutil.Error, AttributeError):
            pass
        lines: list[str] = []

        def read_err():  # HandBrake's log; the end has the summary (frames deinterlaced, errors)
            for line in proc.stderr:  # type: ignore[union-attr]
                lines.append(line.rstrip())
                del lines[:-400]

        threading.Thread(target=read_err, daemon=True).start()
        heard = [time.time()]  # last time HandBrake printed anything

        def watchdog():  # a HandBrake that goes silent (stuck on a damaged file) must not stall the worker
            while proc.poll() is None:
                if not self._paused_now and time.time() - heard[0] > HANDBRAKE_SILENCE:
                    log.warning("HandBrake printed nothing for %d minutes; stopping it", HANDBRAKE_SILENCE // 60)
                    self._kill(proc, handle)
                    return
                time.sleep(5)

        threading.Thread(target=watchdog, daemon=True).start()
        name = os.path.basename(cmd[cmd.index("-i") + 1])
        duration = float(info.get("duration") or 0)
        last, pct = 0.0, 0.0
        share = ENCODE_SHARE - 3  # the last few percent: putting the tracks back
        try:
            for line in proc.stdout:  # type: ignore[union-attr]  (text mode turns HandBrake's \r into lines)
                heard[0] = time.time()
                got = handbrake.progress(line)
                if not got:
                    continue
                p, fps, eta = got
                pct = p * share / 100
                if self.stop_event.is_set():
                    raise Cancelled("Worker stopped")
                if time.time() - last < REPORT_EVERY:
                    continue
                last = time.time()
                note = used
                if fps and duration:
                    source_fps = float((info.get("video") or [{}])[0].get("fps") or 0) or 24
                    note += f" · {fps / source_fps:.1f}×"
                if eta:
                    note += f" · about {converter._eta(eta)} left"
                self._set("working", f"{name}: {pct:.0f}%", progress=pct)
                action = self._report(jid, pct, note, used)
                hold = self._local_hold()
                if action == "pause" or hold:
                    self._pause(handle, jid, pct, used, hold)
        except BaseException:
            self._kill(proc, handle)
            raise
        proc.wait()
        text = "\n".join(lines)
        errors = [ln for ln in lines if re.search(r"error|failed|invalid", ln, re.I)]
        return proc.returncode, ("; ".join(errors[-3:]) or f"exit code {proc.returncode}"), text

    def _retry(self, call: Callable[[], dict[str, Any]], tries: int = 4) -> dict[str, Any]:
        """After hours of encoding, don't lose the result to a short network hiccup."""
        for attempt in range(tries):
            try:
                return call()
            except ServerError as e:
                if attempt == tries - 1 or "Can't reach" not in str(e):
                    raise
                log.warning("%s; trying again in 15 seconds", e)
                self.stop_event.wait(15)
        raise ServerError("unreachable")

    def _fail(self, jid: int, message: str) -> None:
        self._set("error", message, progress=None)
        try:
            self.server.call("fail", job_id=jid, message=message)
        except ServerError as e:
            log.warning("Couldn't report the failure: %s", e)

    @staticmethod
    def _remove(path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    def _report(self, jid: int, pct: float | None, message: str, encoder: str) -> str:
        """Send progress. Returns the server's answer: continue, pause or cancel."""
        try:
            answer = self.server.call("progress", job_id=jid, progress=pct, message=message, encoder=encoder)
        except ServerError as e:
            log.warning("Progress report failed (will retry): %s", e)
            return "continue"  # keep working through short network hiccups
        if answer.get("action") == "cancel":
            raise Cancelled(answer.get("reason") or "Cancelled on the NAS")
        if answer.get("action") == "pause":
            self.state["pause_reason"] = answer.get("reason")
        return answer.get("action", "continue")

    def _encode(self, cmd: list[str], jid: int, info: dict, encoder: str) -> tuple[int, str]:
        import psutil
        duration = float(info.get("duration") or 0)
        fps = float((info.get("video") or [{}])[0].get("fps") or 0)
        name = os.path.basename(cmd[cmd.index("-i") + 1])
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", creationflags=probe.NO_WINDOW)
        handle = psutil.Process(proc.pid)
        try:  # keep the computer responsive while converting
            handle.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
        except (psutil.Error, AttributeError):
            pass
        tail: list[str] = []

        def read_err():
            for line in proc.stderr:  # type: ignore[union-attr]
                tail.append(line.rstrip())
                del tail[:-20]

        threading.Thread(target=read_err, daemon=True).start()
        report: dict[str, str] = {}
        last = 0.0
        pct: float | None = 0.0
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                key, sep, value = line.strip().partition("=")
                if sep:
                    report[key] = value
                if key != "progress":
                    continue
                p, speed = converter.progress_from(report, duration, fps)
                report = {}
                if p is not None:
                    pct = p * ENCODE_SHARE / 100
                if self.stop_event.is_set():
                    raise Cancelled("Worker stopped")
                if time.time() - last < REPORT_EVERY and value != "end":
                    continue
                last = time.time()
                note = converter.ENCODER_NAMES.get(encoder, encoder)
                if speed and p is not None and duration:
                    note += f" · {speed:.1f}× · about {converter._eta(duration * (1 - p / 100) / speed)} left"
                self._set("working", f"{name}: {pct or 0:.0f}%", progress=pct)
                action = self._report(jid, pct, note, encoder)
                hold = self._local_hold()
                if action == "pause" or hold:
                    self._pause(handle, jid, pct, encoder, hold)
        except BaseException:
            self._kill(proc, handle)
            raise
        proc.wait()
        return proc.returncode, converter.ffmpeg_error(proc.returncode, tail)

    def _pause(self, handle, jid: int, pct: float | None, encoder: str, hold: str | None) -> None:
        """Freeze ffmpeg until the server and this computer both say go. Keeps reporting so the job's lease
        stays alive."""
        import psutil
        try:
            handle.suspend()
        except psutil.Error:
            return
        self._paused_now = True
        try:
            while not self.stop_event.is_set():
                hold = self._local_hold()
                if hold:
                    self._set("paused", hold, progress=pct)
                    action = self._report(jid, pct, f"Paused on the worker: {hold}", encoder)
                else:
                    action = self._report(jid, pct, "Resuming", encoder)
                    if action != "pause":
                        break
                    self._set("paused", self.state.get("pause_reason") or "Paused by the NAS", progress=pct)
                self.stop_event.wait(PAUSE_POLL)
        finally:
            self._paused_now = False
            try:
                handle.resume()
            except psutil.Error:
                pass
        if self.stop_event.is_set():
            raise Cancelled("Worker stopped")

    @staticmethod
    def _kill(proc: subprocess.Popen, handle) -> None:
        try:
            handle.resume()
        except Exception:
            pass
        try:
            proc.kill()
            proc.wait(10)
        except Exception:
            pass

    def _copy(self, tmp: Path, staged: str, jid: int, encoder: str) -> None:
        """Copy the result into the original's folder on the NAS, reporting as it goes."""
        total = os.path.getsize(tmp) or 1
        done = 0
        last = 0.0
        name = os.path.basename(staged)
        try:
            with open(tmp, "rb") as fin, open(staged, "wb") as fout:
                while True:
                    chunk = fin.read(COPY_CHUNK)
                    if not chunk:
                        break
                    fout.write(chunk)
                    done += len(chunk)
                    if time.time() - last >= REPORT_EVERY:
                        last = time.time()
                        pct = ENCODE_SHARE + (99.9 - ENCODE_SHARE) * done / total
                        self._set("working", f"Copying to the NAS: {done * 100 / total:.0f}%", progress=pct)
                        self._report(jid, pct, f"Copying to the NAS ({done * 100 / total:.0f}%)", encoder)
                    if self.stop_event.is_set():
                        raise Cancelled("Worker stopped")
        except BaseException:
            self._remove(staged)
            raise
        log.info("Copied %s (%.1f GB)", name, total / 1e9)


# ---------------------------------------------------------------- command line / Docker

def default_config_path() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home())) / "Nativarr Worker" / "worker.json"
    return config.CONFIG_DIR / "worker.json"


def parse_maps(values: list[str]) -> list[Mapping]:
    out = []
    for v in values:
        nas, sep, local = v.partition("=")
        if sep and nas.strip() and local.strip():
            out.append(Mapping(nas.strip(), local.strip()))
    return out


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=os.environ.get("NATIVARR_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description="Convert videos for a Nativarr server on another machine.")
    ap.add_argument("--server", default=os.environ.get("NATIVARR_SERVER", ""), help="e.g. http://192.168.1.81:8484")
    ap.add_argument("--token", default=os.environ.get("NATIVARR_WORKER_TOKEN", ""), help="from the Workers page")
    ap.add_argument("--name", default=os.environ.get("NATIVARR_WORKER_NAME", ""))
    ap.add_argument("--map", action="append", default=[],
                    help="SERVER_PATH=LOCAL_PATH, e.g. /media=/mnt/plex (repeatable; NATIVARR_PATH_MAP, comma-separated)")
    ap.add_argument("--encoder", default=os.environ.get("NATIVARR_ENCODER", ""))
    ap.add_argument("--config", default=str(default_config_path()))
    args = ap.parse_args(argv)

    path = Path(args.config)
    cfg = WorkerConfig.load(path)
    cfg.server = args.server or cfg.server
    cfg.token = args.token or cfg.token
    cfg.name = args.name or cfg.name
    cfg.encoder = args.encoder or cfg.encoder
    maps = args.map + [m for m in os.environ.get("NATIVARR_PATH_MAP", "").split(",") if m.strip()]
    if maps:
        cfg.mappings = parse_maps(maps)
    if not cfg.mappings:
        cfg.mappings = [Mapping("/media", "/media")]  # Docker: mount the media share at the same path
    if os.environ.get("NATIVARR_TEMP_DIR"):
        cfg.temp_dir = os.environ["NATIVARR_TEMP_DIR"]
    elif not cfg.temp_dir and os.name != "nt":
        cfg.temp_dir = str(config.CACHE_DIR)
    if not cfg.server or not cfg.token:
        ap.error("--server and --token are required (or NATIVARR_SERVER and NATIVARR_WORKER_TOKEN)")
    try:
        cfg.save(path)  # keeps the worker id, so it shows up as the same worker after a restart
    except OSError as e:
        log.warning("Couldn't save %s: %s", path, e)
    log.info("Nativarr worker %s: %s → %s", __version__, cfg.name, cfg.server)
    w = Worker(cfg)
    if os.environ.get("NATIVARR_MODE", "").lower() == "worker":
        serve_health(w, int(os.environ.get("NATIVARR_PORT", "8484")))
    w.run()


def serve_health(w: Worker, port: int) -> None:
    """Docker's health check calls /health; /status shows what the worker is doing."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/health", "/status", "/"):
                self.send_error(404)
                return
            body = json.dumps({"ok": True, "version": __version__, "name": w.cfg.name, **w.state}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    except OSError as e:
        log.warning("Status page not started on port %s: %s", port, e)
        return
    threading.Thread(target=server.serve_forever, daemon=True, name="health").start()


if __name__ == "__main__":
    main()

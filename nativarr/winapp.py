"""Nativarr Worker for Windows: a tray app that converts videos for Nativarr on your NAS using this PC's GPU.

Built into "Nativarr Worker.exe" with PyInstaller (see packaging/windows). Settings live in
%APPDATA%\\Nativarr Worker\\worker.json, the log next to them.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path


def app_dir() -> Path:
    """Folder of the .exe (or the repo when run from source)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    return Path(os.environ.get("APPDATA") or Path.home()) / "Nativarr Worker"


def _setup_env() -> None:
    """Point Nativarr at the bundled ffmpeg before any of its modules are imported."""
    for folder in (app_dir() / "ffmpeg", app_dir() / "ffmpeg" / "bin"):
        if (folder / "ffmpeg.exe").exists():
            os.environ.setdefault("NATIVARR_FFMPEG", str(folder / "ffmpeg.exe"))
            os.environ.setdefault("NATIVARR_FFPROBE", str(folder / "ffprobe.exe"))
            break
    for folder in (app_dir() / "handbrake", app_dir()):
        if (folder / "HandBrakeCLI.exe").exists():
            os.environ.setdefault("NATIVARR_HANDBRAKE", str(folder / "HandBrakeCLI.exe"))
            break
    os.environ.setdefault("NATIVARR_CONFIG_DIR", str(data_dir()))
    import tempfile
    os.environ.setdefault("NATIVARR_CACHE_DIR", str(Path(tempfile.gettempdir()) / "Nativarr Worker"))


_setup_env()

import json  # noqa: E402
import logging  # noqa: E402
import queue  # noqa: E402
import threading  # noqa: E402
import webbrowser  # noqa: E402
from logging.handlers import RotatingFileHandler  # noqa: E402
from urllib.parse import urlparse  # noqa: E402

from PIL import Image, ImageDraw  # noqa: E402

from nativarr import __version__, converter, probe, updater  # noqa: E402
from nativarr.worker import Hooks, Mapping, Server, ServerError, Worker, WorkerConfig, to_local  # noqa: E402

log = logging.getLogger("nativarr.winapp")
CONFIG_FILE = data_dir() / "worker.json"
LOG_FILE = data_dir() / "worker.log"
APP_NAME = "Nativarr Worker"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

COLORS = {"working": "#2bb39a", "idle": "#2bb39a", "paused": "#d29922", "error": "#f85149",
          "connecting": "#8b98a5", "starting": "#8b98a5", "stopped": "#8b98a5", "setup": "#8b98a5"}
STATUS_WORDS = {"working": "Converting", "idle": "Ready", "paused": "Paused", "error": "Problem",
                "connecting": "Connecting", "starting": "Starting", "stopped": "Stopped", "setup": "Not set up yet"}
ENGINE_CHOICES = [("auto", "HandBrake (recommended: handles interlaced and TV sources)"),
                  ("ffmpeg", "ffmpeg only")]
ENCODER_CHOICES = [("auto", "Automatic (fastest that works)"), ("hevc_nvenc", "NVIDIA NVENC"),
                   ("hevc_amf", "AMD AMF"), ("hevc_qsv", "Intel Quick Sync"), ("libx265", "Software (x265, slow)")]


# ---------------------------------------------------------------- icon

def make_icon(color: str = "#2bb39a", size: int = 64) -> Image.Image:
    """The Nativarr logo (two chevrons on a rounded square), drawn in the status color."""
    big = 256
    s = big / 64
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, big - 1, big - 1), radius=int(14 * s), fill=color)
    dark = (15, 26, 31, 255)
    d.polygon([(14 * s, 18 * s), (28 * s, 18 * s), (38 * s, 32 * s), (28 * s, 46 * s), (14 * s, 46 * s),
               (24 * s, 32 * s)], fill=dark)
    layer = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    ImageDraw.Draw(layer).polygon([(32 * s, 18 * s), (42 * s, 18 * s), (52 * s, 32 * s), (42 * s, 46 * s),
                                   (32 * s, 46 * s), (42 * s, 32 * s)], fill=(15, 26, 31, 140))
    img = Image.alpha_composite(img, layer)
    return img.resize((size, size), Image.LANCZOS)


# ---------------------------------------------------------------- Windows bits

def keep_awake(on: bool) -> None:
    """Stop Windows from sleeping while a conversion runs (the screen may still turn off)."""
    if os.name != "nt":
        return
    import ctypes
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))


def on_battery() -> bool:
    try:
        import psutil
        b = psutil.sensors_battery()
        return bool(b and not b.power_plugged)
    except Exception:
        return False


def set_start_with_windows(on: bool) -> None:
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if on:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, f'"{sys.executable}"')
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


def repair_startup_entry() -> None:
    """If "start when I sign in" points at another copy of the worker (an old unzipped one in Downloads, say),
    point it at this one. Doesn't create the entry: that's the installer's or the settings window's job."""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            current, _ = winreg.QueryValueEx(key, APP_NAME)
            wanted = f'"{sys.executable}"'
            if current.strip().lower() != wanted.lower():
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, wanted)
                log.info("Startup entry moved from %s to %s", current, wanted)
    except OSError:
        pass  # no entry: the person didn't ask to start with Windows


def already_running() -> bool:
    if os.name != "nt":
        return False
    import ctypes
    already_running.handle = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\NativarrWorker")  # type: ignore[attr-defined]
    return ctypes.windll.kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS


def message_box(text: str, title: str = APP_NAME) -> None:
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)
    else:
        print(text)


# ---------------------------------------------------------------- tray app

class WinHooks(Hooks):
    def __init__(self, app: "App"):
        self.app = app

    def hold_reason(self) -> str | None:
        if self.app.updating:
            return f"Updating to v{self.app.updating}: back in a minute"
        if self.app.cfg.pause_on_battery and on_battery():
            return "Paused: running on battery. Plug in to continue."
        return None

    def busy(self, busy: bool) -> None:
        keep_awake(busy)

    def changed(self, state: dict) -> None:
        self.app.refresh(state)


class App:
    def __init__(self):
        self.cfg = WorkerConfig.load(CONFIG_FILE)
        self.worker: Worker | None = None
        self.thread: threading.Thread | None = None
        self.ui: queue.Queue = queue.Queue()
        self.icon = None
        self.state: dict = {"status": "setup", "detail": "Open Settings to connect to Nativarr"}
        self._last_notified: str | None = None
        self._icons = {c: make_icon(c) for c in set(COLORS.values())}
        self.updating: str | None = None      # the version being installed (no new jobs meanwhile)
        self._update_busy = False
        self._update_told: str | None = None  # "update available" shown once per version when auto is off
        self._update_failed_at = 0.0

    # -- worker thread
    def configured(self) -> bool:
        return bool(self.cfg.server and self.cfg.token and self.cfg.mappings)

    def start_worker(self) -> None:
        self.stop_worker()
        if not self.configured():
            self.refresh({"status": "setup", "detail": "Open Settings to connect to Nativarr"})
            return
        self.worker = Worker(self.cfg, WinHooks(self))
        self.thread = threading.Thread(target=self.worker.run, daemon=True, name="worker")
        self.thread.start()

    def stop_worker(self) -> None:
        if self.worker:
            self.worker.stop()
            if self.thread:
                self.thread.join(timeout=15)
        self.worker = None
        keep_awake(False)

    # -- tray
    def refresh(self, state: dict) -> None:
        self.state = state
        server = self.worker.server_version if self.worker else None
        if server and server != "0" and server != getattr(self, "_seen_server", None):
            self._seen_server = server  # the NAS was updated (or just connected): see if this app should follow
            self.ui.put("auto-update")
        if not self.icon:
            return
        status = state.get("status", "idle")
        self.icon.icon = self._icons[COLORS.get(status, COLORS["idle"])]
        title = f"{APP_NAME}: {STATUS_WORDS.get(status, status)}"
        if state.get("detail"):
            title += f"\n{state['detail']}"
        self.icon.title = title[:127]  # Windows limit for tray tooltips
        self.icon.update_menu()
        last = (self.worker.state.get("last") if self.worker else None) or None
        if last and json.dumps(last) != self._last_notified:
            self._last_notified = json.dumps(last)
            try:
                self.icon.notify(last.get("message") or last.get("status") or "", last.get("name") or APP_NAME)
            except Exception:
                pass

    def status_text(self, _item=None) -> str:
        s = self.state
        words = STATUS_WORDS.get(s.get("status"), s.get("status", ""))
        detail = s.get("detail") or ""
        return f"{words}: {detail}"[:90] if detail else words

    def paused(self, _item=None) -> bool:
        return bool(self.worker and self.worker.local_pause)

    def toggle_pause(self, *_):
        if self.worker:
            self.worker.local_pause = not self.worker.local_pause
            self.refresh({**self.state, "status": "paused" if self.worker.local_pause else "idle",
                          "detail": "Paused on this computer" if self.worker.local_pause else "Resuming…"})

    def build_tray(self):
        import pystray
        item = pystray.MenuItem
        menu = pystray.Menu(
            item(self.status_text, None, enabled=False),
            pystray.Menu.SEPARATOR,
            item("Open Nativarr", lambda *_: self.cfg.server and webbrowser.open(self._url()), default=True),
            item("Pause converting", self.toggle_pause, checked=self.paused),
            item("Settings…", lambda *_: self.ui.put("settings")),
            item("Open log folder", lambda *_: os.startfile(str(data_dir())) if os.name == "nt" else None),
            item("Check for updates", lambda *_: self.ui.put("check-update")),
            pystray.Menu.SEPARATOR,
            item(f"About (version {__version__})",
                 lambda *_: webbrowser.open("https://github.com/WebDevHero2010/nativarr#remote-workers")),
            item("Quit", lambda *_: self.ui.put("quit")),
        )
        self.icon = pystray.Icon("nativarr-worker", self._icons[COLORS["setup"]], APP_NAME, menu)

    def _url(self) -> str:
        url = self.cfg.server.strip()
        return url if "://" in url else "http://" + url

    # -- main loop (tkinter owns the main thread; the tray runs in its own thread)
    def run(self) -> None:
        import tkinter as tk
        self.root = tk.Tk()
        self.root.withdraw()
        self.build_tray()
        threading.Thread(target=self.icon.run, daemon=True, name="tray").start()
        self.start_worker()
        if not self.configured():
            self.root.after(500, self.open_settings)
        self.root.after(200, self._poll)
        self.root.after(90_000, self._update_timer)
        self.root.mainloop()

    # -- updates: follow the NAS's version
    def _update_timer(self) -> None:
        self.check_update(manual=False)
        self.root.after(3_600_000, self._update_timer)  # hourly, and right after the NAS is updated (hello)

    def check_update(self, manual: bool) -> None:
        import time
        if self._update_busy:
            if manual:
                message_box(f"Already updating to v{self.updating or '…'}.")
            return
        server = self.worker.server_version if self.worker else None
        version = updater.wanted(__version__, server)
        if not version:
            if manual:
                same = server and server != "0"
                message_box(f"You're up to date: version {__version__}"
                            + (f", and the NAS has {server}." if same else ".")
                            + ("" if same else " (Connect to Nativarr to compare with the NAS.)"))
            return
        if not manual and not self.cfg.auto_update:
            if self._update_told != version and self.icon:
                self._update_told = version
                try:
                    self.icon.notify(f"Version {version} is available (the NAS has it). Use Check for updates in this "
                                     "menu to install it.", APP_NAME)
                except Exception:
                    pass
            return
        if not manual and time.time() - self._update_failed_at < 3 * 3600:
            return  # it failed a moment ago; try again later
        self._update_busy = True
        threading.Thread(target=self._do_update, args=(version, manual), daemon=True, name="update").start()

    def _do_update(self, version: str, manual: bool) -> None:
        import time
        log.info("Updating to %s (the NAS's version)", version)
        try:
            setup = updater.download(version)
        except updater.UpdateError as e:
            log.warning("Update failed: %s", e)
            self._update_failed_at = time.time()
            self._update_busy = False
            if manual:
                message_box(f"Couldn't update: {e}\n\nYou can download the Setup from GitHub instead.")
            return
        self.updating = version  # no new jobs from now on; let a running conversion finish
        while self.worker and self.worker.state.get("status") == "working":
            time.sleep(5)
        self.ui.put(("install", str(setup)))

    def _poll(self) -> None:
        try:
            while True:
                action = self.ui.get_nowait()
                if action == "settings":
                    self.open_settings()
                elif action == "check-update":
                    self.check_update(manual=True)
                elif action == "auto-update":
                    self.check_update(manual=False)
                elif isinstance(action, tuple) and action[0] == "install":
                    return self.install_update(Path(action[1]))
                elif action == "quit":
                    return self.quit()
        except queue.Empty:
            pass
        self.root.after(200, self._poll)

    def install_update(self, setup: Path) -> None:
        """Hand any job back, start the Setup (which replaces this app and starts it again), and quit."""
        self.refresh({"status": "stopped", "detail": f"Updating to v{self.updating}…"})
        self.stop_worker()
        try:
            updater.launch(setup)
        except OSError as e:
            log.warning("Couldn't start the update: %s", e)
            self.updating, self._update_busy = None, False
            self.start_worker()
            return
        if self.icon:
            self.icon.stop()
        self.root.destroy()

    def quit(self) -> None:
        self.refresh({"status": "stopped", "detail": "Stopping…"})
        self.stop_worker()
        if self.icon:
            self.icon.stop()
        self.root.destroy()

    def open_settings(self) -> None:
        if getattr(self, "_settings_win", None) is not None:
            self._settings_win.lift()
            return
        SettingsWindow(self)

    def apply(self, cfg: WorkerConfig) -> None:
        self.cfg = cfg
        cfg.save(CONFIG_FILE)
        try:
            set_start_with_windows(cfg.start_with_windows)
        except OSError as e:
            log.warning("Couldn't change the startup setting: %s", e)
        self.start_worker()


# ---------------------------------------------------------------- settings window

class SettingsWindow:
    def __init__(self, app: App):
        import tkinter as tk
        from tkinter import ttk
        self.app = app
        self.tk = tk
        cfg = app.cfg
        w = self.win = tk.Toplevel(app.root)
        app._settings_win = w
        w.title(f"{APP_NAME} settings")
        w.resizable(False, False)
        w.protocol("WM_DELETE_WINDOW", self.close)
        try:
            from PIL import ImageTk
            self._ico = ImageTk.PhotoImage(make_icon(size=32))
            w.iconphoto(False, self._ico)
        except Exception:
            pass
        f = ttk.Frame(w, padding=16)
        f.grid(sticky="nsew")
        mapping = cfg.mappings[0] if cfg.mappings else Mapping("", "")

        self.vars = {
            "server": tk.StringVar(value=cfg.server or "http://"),
            "token": tk.StringVar(value=cfg.token),
            "name": tk.StringVar(value=cfg.name),
            "nas": tk.StringVar(value=mapping.nas),
            "local": tk.StringVar(value=mapping.local),
            "encoder": tk.StringVar(value=dict(ENCODER_CHOICES).get(cfg.encoder, ENCODER_CHOICES[0][1])),
            "engine": tk.StringVar(value=dict(ENGINE_CHOICES).get(cfg.engine, ENGINE_CHOICES[0][1])),
            "temp": tk.StringVar(value=cfg.temp_dir),
            "battery": tk.BooleanVar(value=cfg.pause_on_battery),
            "startup": tk.BooleanVar(value=cfg.start_with_windows),
            "autoupdate": tk.BooleanVar(value=cfg.auto_update),
        }
        r = 0

        def row(label, widget, hint=None, button=None):
            nonlocal r
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=(6, 0))
            widget.grid(row=r, column=1, sticky="we", pady=(6, 0))
            if button:
                button.grid(row=r, column=2, padx=(6, 0), pady=(6, 0))
            r += 1
            if hint:
                ttk.Label(f, text=hint, foreground="#666", wraplength=420).grid(row=r, column=1, columnspan=2, sticky="w")
                r += 1

        ttk.Label(f, text="Connect to Nativarr", font=("Segoe UI", 12, "bold")).grid(row=r, column=0, columnspan=3, sticky="w")
        r += 1
        ttk.Label(f, text="In Nativarr, open Convert → Remote workers → Add a worker, and copy the address and token.",
                  wraplength=520).grid(row=r, column=0, columnspan=3, sticky="w", pady=(2, 6))
        r += 1
        row("Nativarr address", ttk.Entry(f, textvariable=self.vars["server"], width=48), "For example http://192.168.1.81:8484")
        row("Worker token", ttk.Entry(f, textvariable=self.vars["token"], width=48, show="•"))
        row("This computer's name", ttk.Entry(f, textvariable=self.vars["name"], width=48), "Shown on the Workers page")

        ttk.Separator(f).grid(row=r, column=0, columnspan=3, sticky="we", pady=12)
        r += 1
        ttk.Label(f, text="Where your videos are", font=("Segoe UI", 12, "bold")).grid(row=r, column=0, columnspan=3, sticky="w")
        r += 1
        row("Media folder on the NAS", ttk.Entry(f, textvariable=self.vars["nas"], width=48),
            "Filled in when you click Test connection (for example /media)")
        row("Same folder on this PC", ttk.Entry(f, textvariable=self.vars["local"], width=48),
            "The network share holding your libraries, for example \\\\192.168.1.81\\Plex. "
            "It must open in File Explorer without asking for a password.",
            ttk.Button(f, text="Browse…", command=lambda: self.pick("local")))

        ttk.Separator(f).grid(row=r, column=0, columnspan=3, sticky="we", pady=12)
        r += 1
        ttk.Label(f, text="This computer", font=("Segoe UI", 12, "bold")).grid(row=r, column=0, columnspan=3, sticky="w")
        r += 1
        row("Encoder", ttk.Combobox(f, textvariable=self.vars["encoder"], values=[v for _, v in ENCODER_CHOICES],
                                    state="readonly", width=45))
        row("Converter", ttk.Combobox(f, textvariable=self.vars["engine"], values=[v for _, v in ENGINE_CHOICES],
                                      state="readonly", width=45),
            "HandBrake encodes the video; the original's audio and subtitles are copied back untouched.")
        row("Temporary folder", ttk.Entry(f, textvariable=self.vars["temp"], width=48),
            "Leave empty for the Windows temp folder. Needs free space about the size of the movie being converted.",
            ttk.Button(f, text="Browse…", command=lambda: self.pick("temp")))
        ttk.Checkbutton(f, text="Pause while running on battery", variable=self.vars["battery"]).grid(
            row=r, column=1, sticky="w", pady=(8, 0))
        r += 1
        ttk.Checkbutton(f, text="Start when I sign in to Windows", variable=self.vars["startup"]).grid(
            row=r, column=1, sticky="w")
        r += 1
        ttk.Checkbutton(f, text="Install updates automatically (matches the NAS's version, between conversions)",
                        variable=self.vars["autoupdate"]).grid(row=r, column=1, columnspan=2, sticky="w")
        r += 1

        self.result = ttk.Label(f, text="", wraplength=520)
        self.result.grid(row=r, column=0, columnspan=3, sticky="w", pady=(12, 0))
        r += 1
        buttons = ttk.Frame(f)
        buttons.grid(row=r, column=0, columnspan=3, sticky="e", pady=(12, 0))
        self.test_btn = ttk.Button(buttons, text="Test connection", command=self.test)
        self.test_btn.pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self.close).pack(side="left", padx=6)
        ttk.Button(buttons, text="Save", command=self.save).pack(side="left")
        w.update_idletasks()
        w.geometry(f"+{(w.winfo_screenwidth() - w.winfo_width()) // 2}+{(w.winfo_screenheight() - w.winfo_height()) // 3}")
        w.lift()
        w.focus_force()

    def pick(self, key: str) -> None:
        from tkinter import filedialog
        folder = filedialog.askdirectory(parent=self.win, initialdir=self.vars[key].get() or None)
        if folder:
            self.vars[key].set(os.path.normpath(folder))

    def collect(self) -> WorkerConfig:
        v = {k: var.get() for k, var in self.vars.items()}
        encoder = next((k for k, label in ENCODER_CHOICES if label == v["encoder"]), "auto")
        engine = next((k for k, label in ENGINE_CHOICES if label == v["engine"]), "auto")
        nas = v["nas"].strip() or "/media"
        local = v["local"].strip()
        server = v["server"].strip()
        if server in ("http://", "https://"):
            server = ""
        return WorkerConfig(server=server, token=v["token"].strip(), name=v["name"].strip() or "Worker",
                            id=self.app.cfg.id, mappings=[Mapping(nas, local)] if local else [],
                            encoder=encoder, engine=engine, temp_dir=v["temp"].strip(), pause_on_battery=v["battery"],
                            start_with_windows=v["startup"], auto_update=v["autoupdate"])

    def say(self, text: str, ok: bool | None = None) -> None:
        color = {True: "#1a7f37", False: "#cf222e", None: "#444"}[ok]
        self.result.configure(text=text, foreground=color)

    def test(self) -> None:
        cfg = self.collect()
        if not cfg.server or not cfg.token:
            return self.say("Enter the Nativarr address and the worker token first.", False)
        self.say("Testing…")
        self.test_btn.state(["disabled"])
        nas_now = self.vars["nas"].get().strip()      # read the fields here: tkinter isn't thread-safe
        local_now = self.vars["local"].get().strip()

        def work():
            try:
                info = Server(cfg).call("hello", id=cfg.id, name=cfg.name, version=__version__, platform="Windows",
                                        hardware=[], encoders=[])
            except ServerError as e:
                problem = str(e)
                return self.win.after(0, lambda: self.done_test(problem, False))
            root = info.get("media_root") or ""
            if root and (not nas_now or not cfg.mappings):
                self.win.after(0, lambda: self.vars["nas"].set(root))
            if root and not local_now:
                host = urlparse(cfg.server if "://" in cfg.server else "http://" + cfg.server).hostname or ""
                self.win.after(0, lambda: self.vars["local"].set(f"\\\\{host}\\"))
                return self.win.after(0, lambda: self.done_test(
                    f"Connected to Nativarr {info.get('server_version')}. Now finish the network folder "
                    f"(the share that holds your libraries) and test again.", None))
            nas = nas_now or root
            maps = [Mapping(nas, cfg.mappings[0].local)] if cfg.mappings else []
            libs = info.get("libraries") or []
            missing = [p for p in libs if not (to_local(p, maps) and os.path.isdir(to_local(p, maps)))]
            if missing:
                where = to_local(missing[0], maps) or f"(no folder set for {missing[0]})"
                text = (f"Connected to Nativarr {info.get('server_version')}, but this PC can't open "
                        f"{len(missing)} of {len(libs)} libraries, e.g. {where}. Check the network folder.")
                return self.win.after(0, lambda: self.done_test(text, False))
            text = f"All good: connected to Nativarr {info.get('server_version')} and found all {len(libs)} libraries."
            self.win.after(0, lambda: self.done_test(text, True))

        threading.Thread(target=work, daemon=True).start()

    def done_test(self, text: str, ok: bool | None) -> None:
        self.test_btn.state(["!disabled"])
        self.say(text, ok)

    def save(self) -> None:
        cfg = self.collect()
        if not cfg.server or not cfg.token:
            return self.say("Enter the Nativarr address and the worker token.", False)
        if not cfg.mappings:
            return self.say("Enter the network folder that holds your libraries.", False)
        self.app.apply(cfg)
        self.close()

    def close(self) -> None:
        self.app._settings_win = None
        self.win.destroy()


# ---------------------------------------------------------------- self test (used by the build)

def self_test(out_file: str) -> int:
    """Check the packaged app: modules load, ffmpeg runs, and a short clip converts. Writes a JSON report."""
    import tempfile
    report: dict = {"version": __version__, "ffmpeg": converter.FFMPEG, "ffprobe": probe.FFPROBE}
    code = 1
    try:
        import pystray  # noqa: F401  (packaging check)
        import tkinter  # noqa: F401
        make_icon().save(Path(tempfile.gettempdir()) / "nativarr-icon-test.png")
        from nativarr import config
        s = config.Settings()
        report["encoders"] = converter.detect_encoders(s)
        report["hardware"] = converter.state.get("hardware")
        tmp = Path(tempfile.mkdtemp())
        src = tmp / "in.mp4"
        import subprocess
        subprocess.run([converter.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=3",
                        "-f", "lavfi", "-i", "sine=duration=3", "-c:v", "libx264", "-b:v", "3M", "-c:a", "aac", str(src)],
                       check=True, creationflags=probe.NO_WINDOW)
        info = probe.probe(str(src))
        encoder = converter.choose_encoder(s)
        report["encoder"] = encoder
        out = tmp / "out.mp4"
        for cmd in converter.build_commands(str(src), str(out), encoder, s, info):
            r = subprocess.run(cmd, capture_output=True, text=True, creationflags=probe.NO_WINDOW)
            if r.returncode == 0:
                break
            report.setdefault("attempt_errors", []).append(r.stderr[-300:])
        result = probe.probe(str(out))
        report["output_codec"] = result["video"][0]["codec"]
        report["mapping_example"] = to_local("/media/Movies/A (2000)/a.mkv", [Mapping("/media", r"\\nas\Plex")])
        code = 0 if report["output_codec"] == "hevc" else 1
        from nativarr import handbrake
        hb = handbrake.find()
        report["handbrake"] = hb
        if hb:  # the bundled HandBrake: encode the same clip, put its audio back, check the result
            report["handbrake_version"] = handbrake.version(hb)
            video, final = tmp / "hb.mkv", tmp / "hb-final.mkv"
            r = subprocess.run(handbrake.video_command(hb, str(src), str(video), "x265", 24), capture_output=True,
                               text=True, errors="replace", creationflags=probe.NO_WINDOW)
            report["handbrake_exit"] = r.returncode
            subprocess.run(handbrake.remux_command(converter.FFMPEG, str(video), str(src), str(final)),
                           check=True, creationflags=probe.NO_WINDOW)
            hbinfo = probe.probe(str(final))
            report["handbrake_output"] = [hbinfo["video"][0]["codec"], len(hbinfo["audio"])]
            if report["handbrake_output"] != ["hevc", 1]:
                code = 1
    except Exception as e:  # report anything
        import traceback
        report["error"] = f"{e}\n{traceback.format_exc()}"
    Path(out_file).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return code


# ---------------------------------------------------------------- entry point

def main() -> None:
    data_dir().mkdir(parents=True, exist_ok=True)
    if len(sys.argv) >= 3 and sys.argv[1] == "--self-test":
        sys.exit(self_test(sys.argv[2]))
    handler = RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("%s %s starting (ffmpeg: %s)", APP_NAME, __version__, converter.FFMPEG)
    if already_running():
        message_box(f"{APP_NAME} is already running. Look for its icon in the taskbar's notification area "
                    "(click the ^ arrow if you don't see it).")
        return
    repair_startup_entry()
    try:
        App().run()
    except Exception:
        log.exception("Crashed")
        message_box(f"{APP_NAME} hit an error and has to close. Details are in {LOG_FILE}.")
        raise


if __name__ == "__main__":
    main()

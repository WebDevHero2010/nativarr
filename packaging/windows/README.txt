Nativarr Worker for Windows
===========================

Converts videos for Nativarr on your NAS using this PC's graphics card
(NVIDIA NVENC, AMD AMF or Intel Quick Sync; software x265 otherwise).

1. This is the portable copy: run "Nativarr Worker.exe" from a folder you'll
   keep (not Downloads). Most people should use Nativarr-Worker-Setup.exe
   instead, which installs it properly. If Windows shows "Windows protected
   your PC", click "More info" and then "Run anyway". The app isn't
   code-signed, which is why that warning appears.
2. In Nativarr, open Convert > Remote workers > Add a worker. Copy the
   address and the token into the worker's settings window.
3. Set "Same folder on this PC" to the network share that holds your
   libraries, for example \\192.168.1.81\Plex, and click Test connection.

The worker lives in the taskbar's notification area (click the ^ arrow).
Settings and the log are in %APPDATA%\Nativarr Worker.

More help: https://github.com/WebDevHero2010/nativarr#remote-workers

HandBrake (in the "handbrake" folder) encodes the video by default. It is a
separate program under the GPL; see https://handbrake.fr and its source at
https://github.com/HandBrake/HandBrake. Choose "ffmpeg only" in the worker's
settings to convert without it.

ffmpeg (in the "ffmpeg" folder) is a separate program under the GPL; see
ffmpeg\LICENSE.txt. Its source is at https://ffmpeg.org and the build comes
from https://github.com/BtbN/FFmpeg-Builds.

# nuvio-mpv-subsync

Automatic subtitle sync for videos that [Nuvio Desktop](https://github.com/NuvioMedia/NuvioDesktop) opens in **mpv** (Linux, Flatpak).
It finds subtitles in your language, times them to the exact video you are playing, and lets you fix a scene with one key.

Unofficial: not affiliated with Nuvio or mpv.

## What it does

- Collects subtitles in your preferred language from the addons installed in Nuvio and drops broken ones.
- Times the subtitle to the current scene first, then fits the whole video in the background.
- Handles offsets that change during the video (different cuts, ad breaks), not only a constant delay.
- Uses the subtitle embedded in the video as a reference and checks the result against the audio. If there is none, or it is wrong, it uses the audio alone.
- Leaves the subtitle alone when it is not confident.
- Remembers the result, so reopening the same file takes a few seconds.

## Requirements

Linux, Nuvio Desktop installed with Flatpak, `mpv` 0.38 or newer, `ffmpeg` and `python3`. No Python packages are needed.
Tested with Nuvio 0.1.45-beta and mpv 0.42.

## Install

```sh
git clone https://github.com/ducky440/nuvio-mpv-subsync.git
cd nuvio-mpv-subsync
./install.sh
```

Restart Nuvio, then in the playback settings:

1. Turn on **External Player**.
2. Under **External Player App**, pick **Choose custom player…** and select
   `~/.var/app/com.nuvio.media.desktop/data/host-player/mpv`
3. Set your preferred subtitle language.
4. Optional: turn on **Forward Subtitles to External Player** as a fallback.

Step-by-step guide and troubleshooting: [INSTALL.txt](INSTALL.txt)

> **Permission note:** the installer gives Nuvio access to `org.freedesktop.Flatpak`. It is needed to start the mpv on your
> system, but it also means Nuvio can run commands outside its sandbox.

## Use

| Key | Action |
|---|---|
| none | Sync starts by itself when a video opens |
| `y` | Press as a line is spoken, then pick that line from the list; the subtitle moves to match |
| `Alt+s` | Run the sync again from scratch |

A manual fix on top of the automatic timing only affects that stretch. The automatic timing takes over again at the next change.

## Limits

- Tested on a handful of TV episodes, with Turkish subtitles. Films, very large files and other languages are untested.
- On a 4 GB episode the first adjustment took about 13-18 seconds and the full fit about 70 seconds. This depends on your connection.
- A few lines can be off around points where the offset jumps. Use `y` there.
- Parts of the video are downloaded a second time for sampling.

## Privacy

Syncing runs on your computer. The tool contacts only the addons installed in Nuvio, the address of the video, and Cinemeta
(to look up a title when Nuvio's records do not contain its ID). It reads Nuvio's settings files and never changes them.

## Uninstall

Remove the `script=` line from `~/.config/mpv/nuvio.conf`, then delete `~/.config/mpv/nuvio` and `~/.cache/nuvio-subfit`.

---
Built with Claude Code.

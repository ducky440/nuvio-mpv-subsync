# nuvio-mpv-subsync

Automatic subtitle sync for videos that [Nuvio Desktop](https://github.com/NuvioMedia/NuvioDesktop) opens in **mpv** (Linux with Flatpak, and Windows).
It finds subtitles in your language, times them to the exact video you are playing, and lets you fix a scene with one key.

Unofficial: not affiliated with Nuvio or mpv.

> **Windows support is new.** It has been tried on one Windows 11 computer with mpv 0.42, on two TV episodes.
> If something does not work, please [open an issue](https://github.com/ducky440/nuvio-mpv-subsync/issues) and say what happened.

## What it does

- Collects subtitles in your preferred language from the addons installed in Nuvio and drops broken ones.
- Times the subtitle to the current scene first, then fits the whole video in the background.
- Recognises subtitles made for another frame rate (such as 25 fps for a 23.976 fps video).
- Handles offsets that change during the video (different cuts, ad breaks), not only a constant delay.
- Uses the subtitle embedded in the video as a reference and checks the result against the audio. If there is none, or it is wrong, it uses the audio alone.
- Leaves the subtitle alone when it is not confident.
- Falls back to the second subtitle language set in Nuvio when there is nothing in the first.
- Checks a subtitle embedded in your language too: one that is incomplete or out of sync is replaced if a better one is found.
- Reads SRT, WebVTT and ASS/SSA, also inside zip or gz files, repairs garbled Turkish letters and removes adverts.
- Remembers the result and your corrections, so reopening the same file takes a few seconds.
- Shows how confident it is. Messages are in Turkish or English, following the subtitle language in Nuvio.

## Requirements

**Linux:** Nuvio Desktop installed with Flatpak, `mpv` 0.38 or newer, `ffmpeg` and `python3`. No Python packages are needed.
Tested with Nuvio 0.1.45-beta and mpv 0.42.

**Windows:** 64-bit Windows 10 (1903) or newer and Nuvio Desktop. The installer downloads whatever else is missing.
Tried on Windows 11 only.

## Install on Linux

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

## Install on Windows

1. Install Nuvio Desktop and open it at least once, then close it.
2. On this page choose **Code > Download ZIP** and extract the whole ZIP.
3. Double-click `install.bat`. No administrator rights are needed.

The installer asks whether it should set up Nuvio and mpv for you:

- **Yes:** downloads mpv if you do not have it, turns on Nuvio's external player and selects mpv. The old Nuvio settings file is
  backed up next to the original. If Nuvio cannot be set up, it shows the steps to do by hand.
- **No:** installs only the sync script and shows the steps. It asks before downloading mpv.

Either way it downloads a private copy of Python (12 MB) and, if you do not have it, ffmpeg (119 MB). Downloads are checked against
fixed SHA256 values. Your own mpv settings are not changed, and the script only runs in mpv windows opened by Nuvio.

## Use

| Key | Action |
|---|---|
| none | Sync starts by itself when a video opens |
| `y` | Press as a line is spoken, then pick that line from the list; the subtitle moves to match, first here and then in the whole video |
| `Alt+y` | Next synced subtitle, if you do not like the translation (up to 5) |
| `Alt+s` | Run the sync again from scratch |

A pick made with `y` is remembered for that video. `Alt+s` clears it.

To hide sound notes such as `[door creaks]`, add this line to `~/.config/mpv/nuvio.conf` (Windows: `mpv.conf`):

```
script-opts-append=subfit-remove_sdh=yes
```

## Update

Linux: `./update.sh`. Windows: `update.bat`.

## Limits

- Tested on a handful of TV episodes, with Turkish subtitles. Films, very large files and other languages are untested.
- On a 4 GB episode the first adjustment took about 13-18 seconds and the full fit about 70 seconds. This depends on your connection.
- These times were measured with version 1.0. Version 1.1 reads less, but has not been timed on a real stream yet.
- A few lines can be off around points where the offset jumps. Use `y` there.
- Parts of the video are downloaded a second time for sampling: 21-27% of a 45-minute test file, more when the match is unclear.
- Stereo sound with loud music is the hardest case; the confidence is then shown as low.

## Privacy

Syncing runs on your computer. The tool contacts only the addons installed in Nuvio, the address of the video, and Cinemeta
(to look up a title when Nuvio's records do not contain its ID). `update.sh` and `update.bat` contact GitHub, only when you run them.
Results and a small log are kept in `~/.cache/nuvio-subfit` (Windows: `%LOCALAPPDATA%\nuvio-subfit`). Links are never written to the log. While syncing it only reads Nuvio's settings files.
The Windows installer changes the player settings (and the subtitle language, if none is set) only if you answer yes.

## Uninstall

**Windows:** run `uninstall.bat`.

**Linux:** remove the `script=` line from `~/.config/mpv/nuvio.conf`, then delete `~/.config/mpv/nuvio` and `~/.cache/nuvio-subfit`.

## Tests

`python3 -m unittest discover tests` checks the sync on made-up sound. `tests/mpv_run.py` drives a real mpv.

## License

[MIT](LICENSE). `speech.rnnn` is the "beguiling-drafter" model from
[GregorR/rnnoise-models](https://github.com/GregorR/rnnoise-models), whose author states that the models are not subject to copyright.

---
Built with Claude Code.

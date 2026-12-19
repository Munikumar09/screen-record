# Interview screen and audio recorder

Record a screen/window, meeting audio, and your microphone on Ubuntu.

## First-time setup

On your friend's Ubuntu machine, clone this repository and run one setup script.
Replace `YOUR_REPOSITORY_URL` with the Git URL you share:

```bash
git clone YOUR_REPOSITORY_URL interview_record
cd interview_record
bash setup.sh
```

If Git is not installed, install it with `sudo apt install git`, or download and
extract the repository ZIP and run `bash setup.sh` in the extracted folder.

The script asks for your Ubuntu password only when it needs `sudo` to install
missing packages. It detects Ubuntu GNOME or KDE Plasma, installs the matching
screen-sharing backend and all capture dependencies, enables Ubuntu's Universe
repository if a required package needs it, and checks the installed libraries.
It is safe to rerun: already-installed packages are skipped. No pip installation
or Python virtual environment is needed.

**Target systems:** Ubuntu 22.04 or newer with a working graphical desktop.
Screen mode uses GNOME's ScreenCast portal, or KDE Plasma's portal in a Wayland
session. Other flavors (for example Xubuntu/Lubuntu) need a compatible ScreenCast
portal for screen mode; the installer offers audio-only mode for these desktops.
An Ubuntu Server/SSH-only session cannot capture a desktop that is not running.
Package installation alone does not add screen-sharing support to an unsupported
desktop. Older/end-of-life releases with unavailable package repositories are
not supported.

Run setup as your **normal user**; it invokes `sudo` for APT itself. If new capture
components were installed, log out and back in before the first recording.
The recorder automatically uses Ubuntu's `/usr/bin/python3`, even if you have
Conda, pyenv, or a virtual environment active.

```bash
# Check packages and capture libraries without installing anything:
bash setup.sh --check

# Audio-only installation and recording on other desktop flavors:
bash setup.sh --audio-only
./record.sh --audio-only

# Explicit backend if automatic desktop detection is unavailable:
bash setup.sh --desktop gnome
# Or, for a KDE Plasma desktop:
bash setup.sh --desktop kde
```

The dependency check does not open the screen picker or capture audio/video.
Make a short trial recording to confirm desktop permissions and device routing.

## Recording

After setup, run from a terminal in your Ubuntu desktop session:

```bash
./record.sh
# Or choose where recordings go:
./record.sh ~/Interviews
```

Choose **one screen or window** in the desktop sharing dialog and click Share.
Recording begins when the terminal displays `RECORDING STARTED`. Press **Ctrl+C**
once to stop, then wait for `Recording finished` while the audio files are saved.
Stopping screen sharing through the desktop indicator also ends the capture.

The default recording folder is
`~/Desktop/interview_recordings/interview_<timestamp>_<unique-id>/`.

| File | Contents |
| --- | --- |
| `complete_interview.mkv` | Selected screen/window, with system audio and microphone mixed together |
| `interviewer.wav` | System audio, without the mix gain |
| `my_voice.wav` | Microphone audio, without the mix gain |
| `complete_interview.wav` | Both audio sources, with gain and a limiter |

Video uses VP8 and AAC audio in an MKV container. The original WAV files remain
16-bit PCM. WAV files use RF64 automatically when needed for long recordings.
Screen mode writes `capture.mkv` during recording; the four finished files are
produced after you stop. Allow space for this temporary capture as well as the
finished files. The temporary file is removed only after successful processing.

To use the original audio-only workflow:

```bash
./record.sh --audio-only ~/Interviews
```

## Dependencies and troubleshooting

Screen recording uses the XDG ScreenCast portal, PipeWire, Python GObject, and
GStreamer. This supports the Ubuntu GNOME Wayland desktop without X11 screen
capture. Other desktops need a working ScreenCast portal backend; this is not a
headless recorder. Use the system Python, with its distro-provided GI bindings.

`setup.sh` installs FFmpeg (including ffprobe), PulseAudio utilities, Python 3 and
GObject bindings, GStreamer and its base/good/PipeWire plugins, PipeWire, the user
D-Bus session package, XDG Desktop Portal, and the GNOME or KDE portal backend.
It uses Ubuntu's APT repositories, without adding a PPA or replacing the existing
PulseAudio/PipeWire audio server. It does not restart desktop services during
installation.

Check the Python bindings and capture plugins without starting a recording:

```bash
bash setup.sh --check
```

Audio-only mode still requires just Bash, FFmpeg, and `pactl`, plus the usual
Ubuntu command-line utilities. Do not run the recorder with `sudo`.

If setup fails, read the APT or missing-library error and rerun `bash setup.sh`
after fixing it. If the screen picker does not appear, log out and back in and
confirm that you are in a supported desktop session. On Plasma, choose the
Wayland session at login. If setup cannot detect your desktop, run it from a
terminal inside that desktop, or use the appropriate `--desktop` override.

## Audio devices and quality

The recorder selects the **current default output's monitor** for system audio
and the **current default microphone**. Select the output used by your meeting
before starting. Devices are fixed for that recording; restart the recorder if
you switch output devices during a call.

Find names with:

```bash
pactl list short sources
```

Override devices and settings using environment variables:

```bash
SYSTEM_SOURCE='bluez_output.C4:60:0A:F1:65:7F.monitor' \
MIC_SOURCE='alsa_input.pci-0000_00_1f.3-platform-skl_hda_dsp_generic.HiFi__Mic1__source' \
./record.sh ~/Interviews

# Lower the screen frame rate or change the mix:
FPS=15 MIC_GAIN=1.5 SYSTEM_GAIN=1.0 ./record.sh
```

Defaults: maximum 30 FPS, native screen/window resolution, approximately
6 Mbit/s VP8 target bitrate, 48 kHz audio, 2× microphone gain, 1× system gain.
The cursor is included if the portal supports it. All sources share one capture
clock; final processing preserves their timestamps. The selected output monitor
captures all sound played through that output, not just the meeting application.

## Interrupted recordings

If capture or processing fails, `capture.mkv` is retained. It contains the video
and separate system/microphone audio tracks. To retry processing into the four
finished files (replacing any partially generated outputs in that folder):

```bash
/usr/bin/python3 screen_recorder.py --finalize '/path/to/interview_<timestamp>_<id>'
```

If you used custom gains or sample rate, supply those again:

```bash
/usr/bin/python3 screen_recorder.py --finalize '/path/to/recording' \
  --mic-gain 1.5 --system-gain 1.0 --sample-rate 48000
```

Abrupt shutdown or a full disk can leave an incomplete capture; recovery depends
on how much data was written. Cancelling the picker does not start audio or video
capture. Missing devices, plugins, or portal services produce an error instead of
silently recording only part of the interview.

## Verification

```bash
bash -n setup.sh record.sh
/usr/bin/python3 -m unittest discover -s tests -v
```

Tests use generated video and tones, without capturing the desktop or microphone.
They require the dependencies above and `ffprobe` (included with FFmpeg).
To verify desktop integration, make a short recording, speak while system audio
plays, move a window, then stop with Ctrl+C and play `complete_interview.mkv`.
Installer tests simulate APT and sudo; they do not install packages on the test
machine. Recordings and Python cache files are excluded from Git by `.gitignore`.

#!/usr/bin/env python3
"""Portal screen capture with synchronized, independently recoverable audio tracks."""

import argparse
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import uuid

INSTALL = "Run bash setup.sh from the project folder (uses Ubuntu's system Python)."
try:
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import Gio, GLib, Gst
except (ImportError, ValueError) as exc:
    sys.exit(f"Screen recording needs Python GObject and GStreamer: {exc}\n{INSTALL}")

BUS = "org.freedesktop.portal.Desktop"
ROOT = "/org/freedesktop/portal/desktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"


class Cancelled(Exception):
    pass


def check_plugins():
    Gst.init(None)
    required = ("pipewiresrc", "pulsesrc", "queue", "videoconvert", "videorate",
                "vp8enc", "audioconvert", "audioresample", "matroskamux", "filesink")
    missing = [name for name in required if not Gst.ElementFactory.find(name)]
    if missing:
        raise RuntimeError(f"Missing GStreamer plugins: {', '.join(missing)}\n{INSTALL}")


class Portal:
    def __init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.session = None
        self.fd = None
        self.pending_loop = None
        self.cancelled = False
        self.closed = False
        self.closed_subscription = None
        self.on_closed = None

    def call(self, interface, method, parameters, path=ROOT):
        return self.bus.call_sync(BUS, path, interface, method, parameters, None,
                                  Gio.DBusCallFlags.NONE, 10000, None)

    def request(self, method, signature, args, options):
        token = "record_" + uuid.uuid4().hex
        sender = self.bus.get_unique_name()[1:].replace(".", "_")
        path = f"{ROOT}/request/{sender}/{token}"
        options = dict(options, handle_token=GLib.Variant("s", token))
        loop = GLib.MainLoop()
        result = []

        def response(_bus, _sender, _path, _interface, _signal, params):
            result.append(params.unpack())
            loop.quit()

        def timeout():
            loop.quit()
            return GLib.SOURCE_REMOVE

        # Subscribe before calling: fast portal responses must not be missed.
        subscription = self.bus.signal_subscribe(
            BUS, "org.freedesktop.portal.Request", "Response", path, None,
            Gio.DBusSignalFlags.NONE, response)
        timer = GLib.timeout_add_seconds(180, timeout)
        self.pending_loop = loop
        try:
            self.call(SCREENCAST, method, GLib.Variant(signature, (*args, options)))
            if not result and not self.cancelled:
                loop.run()
            if self.cancelled:
                raise Cancelled("Screen selection cancelled.")
            if not result:
                raise RuntimeError("Screen-sharing picker timed out. Please try again.")
            code, values = result[0]
            if code == 1:
                raise Cancelled("Screen selection cancelled; no recording was started.")
            if code != 0:
                raise RuntimeError(f"Desktop portal rejected {method} (response {code}).")
            return values
        finally:
            if not result:
                try:
                    self.call("org.freedesktop.portal.Request", "Close", None, path)
                except GLib.Error:
                    pass
            self.pending_loop = None
            self.bus.signal_unsubscribe(subscription)
            if GLib.MainContext.default().find_source_by_id(timer):
                GLib.source_remove(timer)

    def stop(self):
        self.cancelled = True
        if self.pending_loop:
            self.pending_loop.quit()

    def open(self):
        result = self.request("CreateSession", "(a{sv})", (), {
            "session_handle_token": GLib.Variant("s", "record_" + uuid.uuid4().hex)})
        self.session = result["session_handle"]

        def closed(*_args):
            self.closed = True
            self.stop()
            if self.on_closed:
                self.on_closed()

        self.closed_subscription = self.bus.signal_subscribe(
            BUS, "org.freedesktop.portal.Session", "Closed", self.session, None,
            Gio.DBusSignalFlags.NONE, closed)
        properties = self.call("org.freedesktop.DBus.Properties", "GetAll",
                               GLib.Variant("(s)", (SCREENCAST,))).unpack()[0]
        types = properties.get("AvailableSourceTypes", 1) & 3
        options = {"types": GLib.Variant("u", types), "multiple": GLib.Variant("b", False)}
        if properties.get("AvailableCursorModes", 0) & 2:
            options["cursor_mode"] = GLib.Variant("u", 2)
        self.request("SelectSources", "(oa{sv})", (self.session,), options)
        print("Choose a screen or window in the desktop sharing dialog.", flush=True)
        result = self.request("Start", "(osa{sv})", (self.session, ""), {})
        if self.closed:
            raise Cancelled("Screen sharing was closed before recording started.")
        streams = result.get("streams", [])
        if len(streams) != 1:
            raise RuntimeError("The portal did not return one screen/window stream.")
        reply, fd_list = self.bus.call_with_unix_fd_list_sync(
            BUS, ROOT, SCREENCAST, "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (self.session, {})), GLib.VariantType.new("(h)"),
            Gio.DBusCallFlags.NONE, 10000, None, None)
        self.fd = fd_list.get(reply.unpack()[0])
        return streams[0]

    def close(self):
        if self.closed_subscription:
            self.bus.signal_unsubscribe(self.closed_subscription)
        if self.session and not self.closed:
            try:
                self.call("org.freedesktop.portal.Session", "Close", None, self.session)
            except GLib.Error:
                pass
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def make_source(factory, **properties):
    source = Gst.ElementFactory.make(factory)
    if source is None:
        raise RuntimeError(f"Missing GStreamer element: {factory}")
    for name, value in properties.items():
        source.set_property(name.replace("_", "-"), value)
    return source


def create_pipeline(path, video, system, mic, sample_rate=48000, fps=30):
    # A single pipeline clock timestamps all three streams. Capture the raw
    # audio alongside encoded video so no wall-clock/startup offset is guessed.
    pipeline = Gst.parse_launch(
        "matroskamux name=mux offset-to-zero=true ! filesink name=output "
        "queue name=video_queue max-size-buffers=4 max-size-bytes=0 max-size-time=0 "
        "! videoconvert ! videorate drop-only=true "
        f"! video/x-raw,format=I420,framerate={fps}/1 "
        f"! vp8enc deadline=1 cpu-used=8 threads={min(os.cpu_count() or 2, 8)} "
        f"target-bitrate=6000000 keyframe-max-dist={fps * 2} "
        "! queue ! mux.video_0 "
        "queue name=system_queue ! audioconvert ! audioresample "
        f"! audio/x-raw,format=S16LE,rate={sample_rate},channels=2 ! mux.audio_0 "
        "queue name=mic_queue ! audioconvert ! audioresample "
        f"! audio/x-raw,format=S16LE,rate={sample_rate},channels=2 ! mux.audio_1"
    )
    # User paths and device names are set as properties, never pipeline syntax.
    pipeline.get_by_name("output").set_property("location", str(path))
    for source, target in ((video, "video_queue"), (system, "system_queue"), (mic, "mic_queue")):
        pipeline.add(source)
        if not source.link(pipeline.get_by_name(target)):
            raise RuntimeError(f"Cannot link capture source to {target}.")
    pipeline.use_clock(Gst.SystemClock.obtain())
    return pipeline


class Recording:
    def __init__(self, pipeline):
        self.pipeline = pipeline
        self.loop = GLib.MainLoop()
        self.error = None
        self.stopping = False
        self.stop_timer = None
        self.start_timer = None
        self.started = False

    def stop(self):
        if not self.stopping:
            self.stopping = True
            print("\nStopping capture and saving files…", flush=True)
            self.stop_timer = GLib.timeout_add_seconds(15, self.stop_timeout)
            # EOS lets the muxer finish indexes before the pipeline is stopped.
            self.pipeline.send_event(Gst.Event.new_eos())

    def stop_timeout(self):
        self.stop_timer = None
        self.error = "Capture did not finish within 15 seconds; raw capture was kept."
        self.loop.quit()
        return GLib.SOURCE_REMOVE

    def start_timeout(self):
        self.start_timer = None
        self.error = "Capture did not start within 30 seconds. Check screen sharing and audio devices."
        self.loop.quit()
        return GLib.SOURCE_REMOVE

    def message(self, _bus, message):
        if message.type == Gst.MessageType.ERROR:
            error, debug = message.parse_error()
            self.error = f"{message.src.get_name()}: {error.message}"
            if debug:
                print(debug, file=sys.stderr)
            self.loop.quit()
        elif message.type == Gst.MessageType.EOS:
            self.loop.quit()
        elif message.type == Gst.MessageType.STATE_CHANGED and message.src == self.pipeline:
            _old, state, _pending = message.parse_state_changed()
            if state == Gst.State.PLAYING and not self.started:
                self.started = True
                if self.start_timer:
                    GLib.source_remove(self.start_timer)
                    self.start_timer = None
                print("RECORDING STARTED — press Ctrl+C to stop.", flush=True)

    def run(self):
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        handler = bus.connect("message", self.message)
        try:
            self.start_timer = GLib.timeout_add_seconds(30, self.start_timeout)
            if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                raise RuntimeError("Could not start the capture pipeline.")
            self.loop.run()
            if self.error:
                raise RuntimeError(self.error)
            if not self.started:
                raise Cancelled("Recording stopped before capture started.")
        finally:
            self.pipeline.set_state(Gst.State.NULL)
            bus.disconnect(handler)
            bus.remove_signal_watch()
            for timer in (self.start_timer, self.stop_timer):
                if timer:
                    GLib.source_remove(timer)


def limiter_filter():
    # FFmpeg 4.4 (Ubuntu 22.04) only supports the original limiter, with its
    # default ~5 ms lookahead. Enable compensation on releases that offer it.
    help_text = subprocess.run(
        ["ffmpeg", "-hide_banner", "-h", "filter=alimiter"],
        check=True, capture_output=True, text=True,
    ).stdout
    supported = any(line.split()[:1] == ["latency"] for line in help_text.splitlines())
    return "alimiter=limit=0.95" + (":latency=1" if supported else "")


def finalize(output_dir, sample_rate=48000, mic_gain=2.0, system_gain=1.0):
    """Copy the video and reproduce the original WAV outputs and gain/limiter mix."""
    raw = output_dir / "capture.mkv"
    if not raw.is_file():
        raise RuntimeError(f"No raw capture found: {raw}")
    # Respect original timestamps; pad audio to time zero so startup latency
    # does not shift speech relative to the screen or to the other source.
    filters = (
        f"[0:a:0]aresample={sample_rate}:async=1:first_pts=0,"
        f"aformat=sample_fmts=fltp:channel_layouts=stereo,volume={system_gain}[sys];"
        f"[0:a:1]aresample={sample_rate}:async=1:first_pts=0,"
        f"aformat=sample_fmts=fltp:channel_layouts=stereo,volume={mic_gain}[mic];"
        "[sys][mic]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,"
        f"{limiter_filter()},asplit=2[mixwav][mixvideo]"
    )
    command = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", "-y",
               "-i", str(raw), "-filter_complex", filters]
    for track, filename in (("0:a:0", "interviewer.wav"), ("0:a:1", "my_voice.wav")):
        command += ["-map", track, "-af", f"aresample={sample_rate}:async=1:first_pts=0",
                    "-c:a", "pcm_s16le", "-ar", str(sample_rate), "-rf64", "auto",
                    str(output_dir / filename)]
    command += ["-map", "[mixwav]", "-c:a", "pcm_s16le", "-ar", str(sample_rate),
                "-ac", "2", "-rf64", "auto", str(output_dir / "complete_interview.wav"),
                "-map", "0:v:0", "-map", "[mixvideo]", "-c:v", "copy", "-c:a", "aac",
                "-b:a", "192k", "-ar", "48000", str(output_dir / "complete_interview.mkv")]
    print("Creating video with mixed audio and three WAV files…", flush=True)
    subprocess.run(command, check=True)
    # Never remove the recovery file if capture or finalization fails.
    raw.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--finalize", type=Path, metavar="RECORDING_DIR")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--system-source")
    parser.add_argument("--mic-source")
    parser.add_argument("--sample-rate", type=int, default=48000)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--mic-gain", type=float, default=2.0)
    parser.add_argument("--system-gain", type=float, default=1.0)
    args = parser.parse_args()
    if not 8000 <= args.sample_rate <= 192000 or not 1 <= args.fps <= 60:
        parser.error("Sample rate must be 8000–192000 and FPS must be 1–60.")
    if any(not math.isfinite(gain) or gain < 0 for gain in (args.mic_gain, args.system_gain)):
        parser.error("Gains must be finite, non-negative numbers.")
    portal = None
    signal_sources = []
    output_dir = args.finalize or args.output_dir
    try:
        if args.finalize:
            finalize(output_dir, args.sample_rate, args.mic_gain, args.system_gain)
            print(f"Recording finished.\nOutput: {output_dir}")
            return 0
        check_plugins()
        if args.check:
            return 0
        if not output_dir or not args.system_source or not args.mic_source:
            parser.error("Use ./record.sh, or supply --output-dir, --system-source and --mic-source.")
        raw = output_dir / "capture.mkv"
        if raw.exists():
            raise RuntimeError(f"Refusing to overwrite {raw}")
        portal = Portal()
        recorder = None

        def stop():
            if recorder:
                recorder.stop()
            else:
                portal.stop()
            return GLib.SOURCE_CONTINUE

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal_sources.append(GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, stop))
        node, properties = portal.open()
        video = make_source("pipewiresrc", fd=portal.fd, do_timestamp=True)
        if "pipewire-serial" in properties and video.find_property("target-object"):
            video.set_property("target-object", str(properties["pipewire-serial"]))
        else:
            video.set_property("path", str(node))
        if video.find_property("keepalive-time"):
            video.set_property("keepalive-time", 1000 // args.fps)
        if video.find_property("provide-clock"):
            video.set_property("provide-clock", False)
        system = make_source("pulsesrc", device=args.system_source, provide_clock=False)
        mic = make_source("pulsesrc", device=args.mic_source, provide_clock=False)
        pipeline = create_pipeline(raw, video, system, mic, args.sample_rate, args.fps)
        recorder = Recording(pipeline)
        portal.on_closed = recorder.stop
        recorder.run()
        portal.close()
        portal = None
        for source in signal_sources:
            GLib.source_remove(source)
        signal_sources.clear()
        finalize(output_dir, args.sample_rate, args.mic_gain, args.system_gain)
        print(f"Recording finished.\nOutput: {output_dir}")
        return 0
    except (Cancelled, KeyboardInterrupt) as exc:
        print(str(exc) or "Interrupted.", file=sys.stderr)
        return 130
    except (RuntimeError, GLib.Error, OSError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        if portal:
            portal.close()
        for source in signal_sources:
            GLib.source_remove(source)
        if output_dir and (output_dir / "capture.mkv").exists():
            print(f"Raw capture kept at {output_dir / 'capture.mkv'}.\n"
                  "See README.md for recovery instructions.", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())

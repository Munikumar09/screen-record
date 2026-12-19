"""Media integration and recorder lifecycle checks; no real screen/audio capture."""

from array import array
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import screen_recorder as recorder


class MediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        recorder.check_plugins()

    def capture(self, directory, live_stop=False):
        video = recorder.make_source("videotestsrc", is_live=True,
                                     num_buffers=-1 if live_stop else 30)
        system = recorder.make_source("audiotestsrc", is_live=True, freq=440,
                                      volume=0.1, num_buffers=-1 if live_stop else 50)
        mic = recorder.make_source("audiotestsrc", is_live=True, freq=880,
                                   volume=0.1, num_buffers=-1 if live_stop else 50)
        pipeline = recorder.create_pipeline(directory / "capture.mkv", video, system, mic)
        run = recorder.Recording(pipeline)
        if live_stop:
            def stop():
                run.stop()
                return recorder.GLib.SOURCE_REMOVE
            recorder.GLib.timeout_add(1000, stop)
        run.run()

    def probe(self, path):
        return json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]))

    def samples(self, path):
        # Decode a central segment, excluding startup and limiter transients.
        data = subprocess.check_output([
            "ffmpeg", "-v", "error", "-i", str(path), "-ss", "0.2", "-t", "0.5",
            "-ac", "1", "-ar", "48000", "-f", "f32le", "-"])
        samples = array("f", data)
        if sys.byteorder != "little":
            samples.byteswap()
        return samples

    def tone(self, samples, frequency):
        real = sum(s * math.cos(2 * math.pi * frequency * i / 48000) for i, s in enumerate(samples))
        imag = sum(s * math.sin(2 * math.pi * frequency * i / 48000) for i, s in enumerate(samples))
        return 2 * math.hypot(real, imag) / len(samples)

    def test_outputs_include_video_both_voices_and_expected_gains(self):
        with tempfile.TemporaryDirectory(prefix='recording with "quotes" ') as tmp:
            directory = Path(tmp)
            self.capture(directory)
            recorder.finalize(directory)
            self.assertFalse((directory / "capture.mkv").exists())
            video = self.probe(directory / "complete_interview.mkv")
            self.assertEqual([s["codec_type"] for s in video["streams"]], ["video", "audio"])
            self.assertEqual(video["streams"][0]["codec_name"], "vp8")
            self.assertEqual(video["streams"][1]["codec_name"], "aac")
            self.assertAlmostEqual(float(video["streams"][0]["start_time"]),
                                   float(video["streams"][1]["start_time"]), delta=0.08)
            for filename in ("interviewer.wav", "my_voice.wav", "complete_interview.wav"):
                info = self.probe(directory / filename)
                self.assertEqual(info["streams"][0]["codec_name"], "pcm_s16le")
                self.assertEqual(info["streams"][0]["sample_rate"], "48000")
                self.assertAlmostEqual(float(info["format"]["duration"]),
                                       float(video["format"]["duration"]), delta=0.12)
            system = self.samples(directory / "interviewer.wav")
            mic = self.samples(directory / "my_voice.wav")
            mixed = self.samples(directory / "complete_interview.wav")
            self.assertGreater(self.tone(system, 440), 0.09)
            self.assertLess(self.tone(system, 880), 0.005)
            self.assertGreater(self.tone(mic, 880), 0.09)
            self.assertLess(self.tone(mic, 440), 0.005)
            self.assertAlmostEqual(self.tone(mixed, 880) / self.tone(mixed, 440), 2, delta=0.1)
            audio_in_video = self.samples(directory / "complete_interview.mkv")
            self.assertGreater(self.tone(audio_in_video, 440), 0.08)
            self.assertGreater(self.tone(audio_in_video, 880), 0.17)

    def test_stop_flushes_playable_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.capture(directory, live_stop=True)
            raw = self.probe(directory / "capture.mkv")
            self.assertEqual(len(raw["streams"]), 3)
            self.assertGreater(float(raw["format"]["duration"]), 0.5)

    def test_failed_finalization_keeps_raw_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            raw = directory / "capture.mkv"
            raw.write_bytes(b"recovery file")
            with mock.patch.object(recorder.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "ffmpeg")):
                with self.assertRaises(subprocess.CalledProcessError):
                    recorder.finalize(directory)
            self.assertEqual(raw.read_bytes(), b"recovery file")

    def test_limiter_supports_old_and_new_ffmpeg(self):
        for help_text, expected in (("  limit <double>\n", "alimiter=limit=0.95"),
                                    ("  latency <boolean>\n", "alimiter=limit=0.95:latency=1")):
            with self.subTest(help=help_text), mock.patch.object(
                recorder.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, help_text)
            ):
                self.assertEqual(recorder.limiter_filter(), expected)

    def test_sigint_finishes_capture(self):
        code = '''
from pathlib import Path
import signal
import sys
import screen_recorder as r
r.check_plugins()
sources = [r.make_source("videotestsrc", is_live=True),
           r.make_source("audiotestsrc", is_live=True),
           r.make_source("audiotestsrc", is_live=True)]
run = r.Recording(r.create_pipeline(Path(sys.argv[1]) / "capture.mkv", *sources))
def stop():
    run.stop()
    return r.GLib.SOURCE_CONTINUE
r.GLib.unix_signal_add(r.GLib.PRIORITY_DEFAULT, signal.SIGINT, stop)
run.run()
r.finalize(Path(sys.argv[1]))
'''
        with tempfile.TemporaryDirectory() as tmp:
            process = subprocess.Popen([sys.executable, "-u", "-c", code, tmp],
                                       cwd=Path(recorder.__file__).parent,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                # Wait for PLAYING, rather than racing pipeline startup.
                self.assertIn("RECORDING STARTED", process.stdout.readline())
                process.send_signal(signal.SIGINT)
                out, err = process.communicate(timeout=20)
                self.assertEqual(process.returncode, 0, out + err)
                self.assertTrue((Path(tmp) / "complete_interview.mkv").is_file())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()


class PortalTests(unittest.TestCase):
    def portal(self, code):
        portal = recorder.Portal.__new__(recorder.Portal)
        portal.bus = mock.Mock()
        portal.bus.get_unique_name.return_value = ":1.23"
        portal.cancelled = False
        portal.pending_loop = None

        def subscribe(*args):
            def respond():
                args[-1](None, None, None, None, None,
                         recorder.GLib.Variant("(ua{sv})", (code, {})))
                return recorder.GLib.SOURCE_REMOVE
            recorder.GLib.idle_add(respond)
            return 1

        portal.bus.signal_subscribe.side_effect = subscribe
        portal.call = mock.Mock()
        return portal

    def test_picker_cancellation_is_not_success(self):
        portal = self.portal(1)
        with self.assertRaises(recorder.Cancelled):
            portal.request("Start", "(osa{sv})", ("/session", ""), {})
        portal.bus.signal_unsubscribe.assert_called_once_with(1)

    def test_portal_failure_is_reported(self):
        portal = self.portal(2)
        with self.assertRaisesRegex(RuntimeError, "rejected Start"):
            portal.request("Start", "(osa{sv})", ("/session", ""), {})


class CommandLineTests(unittest.TestCase):
    def run_script(self, *args, **env):
        return subprocess.run(["bash", str(Path(recorder.__file__).with_name("record.sh")), *args],
                              env=dict(os.environ, **env), capture_output=True, text=True)

    def test_help_needs_no_desktop_session(self):
        result = self.run_script("--help", DBUS_SESSION_BUS_ADDRESS="invalid")
        self.assertEqual(result.returncode, 0)
        self.assertIn("--audio-only", result.stdout)

    def test_invalid_settings_fail_before_capture(self):
        for settings in ({"FPS": "0"}, {"FPS": "61"}, {"MIC_GAIN": "1;invalid"}, {"SAMPLE_RATE": "0"}):
            with self.subTest(settings=settings):
                result = self.run_script(**settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ERROR:", result.stderr)

    def test_default_devices_audio_only_and_capture_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            scripts = {
                "pactl": '''#!/bin/sh
case "$*" in
  'list short sources') printf '1\tspeakers.monitor\tPipeWire\n2\tlaptop_mic\tPipeWire\n' ;;
  'get-default-sink') echo speakers ;;
  'get-default-source') echo laptop_mic ;;
  *) exit 1 ;;
esac
''',
                "sleep": "#!/bin/sh\nexit 0\n",
                "ffmpeg": '#!/bin/sh\nif [ "$3" = "filter=alimiter" ]; then exit 0; fi\nprintf "%s\\n" "$@" > "$ARG_LOG"\nexit "$FAKE_FFMPEG_EXIT"\n',
            }
            for name, text in scripts.items():
                path = bin_dir / name
                path.write_text(text)
                path.chmod(0o755)
            env = dict(PATH=f"{bin_dir}:{os.environ['PATH']}", SYSTEM_SOURCE="", MIC_SOURCE="",
                       ARG_LOG=str(root / "args"), FAKE_FFMPEG_EXIT="0")
            result = self.run_script("--audio-only", str(root / "output with spaces"), **env)
            self.assertEqual(result.returncode, 0, result.stderr)
            arguments = (root / "args").read_text().splitlines()
            self.assertIn("speakers.monitor", arguments)
            self.assertIn("laptop_mic", arguments)
            self.assertEqual(len([arg for arg in arguments if arg.endswith(".wav")]), 3)
            self.assertIn("Recording finished", result.stdout)
            env["FAKE_FFMPEG_EXIT"] = "7"
            result = self.run_script("--audio-only", str(root / "output"), **env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("FFmpeg exit 7", result.stderr)
            self.assertNotIn("Recording finished", result.stdout)
            # A substring of an existing device must not pass validation.
            env["SYSTEM_SOURCE"] = "speakers"
            result = self.run_script("--audio-only", str(root / "must not exist"), **env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Audio source not found", result.stderr)
            self.assertFalse((root / "must not exist").exists())


if __name__ == "__main__":
    unittest.main()

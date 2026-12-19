"""Exercise installer flows with fake APT/sudo; never modify host packages."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]
FAKE_COMMAND = r'''#!/usr/bin/python3
import json
import os
from pathlib import Path
import subprocess
import sys

name = Path(sys.argv[0]).name
args = sys.argv[1:]
root = Path(os.environ["SETUP_TEST_ROOT"])
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps([name, *args]) + "\n")
state = json.loads((root / "state.json").read_text())
def save():
    (root / "state.json").write_text(json.dumps(state))

if name == "dpkg":
    if args == ["--print-architecture"]:
        print("amd64")
    else:
        sys.exit(subprocess.call(["/usr/bin/dpkg", *args]))
elif name == "dpkg-query":
    architectures = state["installed"].get(args[-1], [])
    for arch in architectures:
        print(arch + " install ok installed")
    sys.exit(0 if architectures else 1)
elif name == "apt-cache":
    available = not (state.get("needs_universe") and not state.get("universe"))
    print("  Candidate: " + ("1.0" if available else "(none)"))
elif name == "apt-get":
    if args[0] == state.get("fail_apt"):
        print("Simulated APT failure", file=sys.stderr)
        sys.exit(100)
    if args[0] == "install":
        for package in args[1:]:
            if not package.startswith("-"):
                state["installed"][package] = ["amd64"]
        save()
elif name == "add-apt-repository":
    state["universe"] = True
    save()
elif name == "sudo":
    if state.get("deny_sudo"):
        sys.exit(1)
    if args != ["-v"]:
        os.execvp(args[0], args)
elif name not in ("ffmpeg", "ffprobe", "pactl"):
    sys.exit("Unexpected fake tool: " + name)
'''


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="installer test ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "project with spaces"
        self.repo.mkdir()
        shutil.copyfile(PROJECT / "setup.sh", self.repo / "setup.sh")
        (self.repo / "record.sh").write_text("#!/bin/bash\nexit 0\n")
        # Record the interpreter used by dependency verification, including when
        # a broken virtual-environment interpreter appears first on PATH.
        (self.repo / "screen_recorder.py").write_text(
            'import os, pathlib, sys\n'
            'pathlib.Path(os.environ["SETUP_TEST_ROOT"], "python-check").write_text(sys.executable)\n'
            'assert sys.argv[1:] == ["--check"]\n'
        )
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        for name in ("sudo", "apt-get", "apt-cache", "dpkg-query", "dpkg",
                     "add-apt-repository", "ffmpeg", "ffprobe", "pactl"):
            path = self.bin_dir / name
            path.write_text(FAKE_COMMAND)
            path.chmod(0o755)
        fake_python = self.bin_dir / "python3"
        fake_python.write_text("#!/bin/sh\necho 'Wrong Python' >&2\nexit 99\n")
        fake_python.chmod(0o755)
        self.write_state(installed={})

    def write_state(self, **state):
        (self.root / "state.json").write_text(json.dumps(state))

    def state(self):
        return json.loads((self.root / "state.json").read_text())

    def calls(self):
        path = self.root / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def run_setup(self, *args, **env):
        # Override only OS discovery after sourcing; no production test hooks
        # or environment variables can redirect the installer's OS checks.
        script = '''
source "$1"
shift
load_os_release() {
    ID="${SETUP_TEST_OS:-ubuntu}"
    VERSION_ID="${SETUP_TEST_VERSION:-24.04}"
    PRETTY_NAME="Test Ubuntu $VERSION_ID"
}
main "$@"
'''
        environment = dict(os.environ, PATH=f"{self.bin_dir}:/usr/bin:/bin",
                           SETUP_TEST_ROOT=str(self.root), XDG_CURRENT_DESKTOP="ubuntu:GNOME",
                           XDG_SESSION_DESKTOP="", DESKTOP_SESSION="")
        environment.update(env)
        return subprocess.run(
            ["/bin/bash", "-c", script, "test", str(self.repo / "setup.sh"), *args],
            env=environment,
            capture_output=True, text=True, timeout=20,
        )

    def assert_no_installs(self, calls=None):
        self.assertFalse(any(call[0] in ("sudo", "apt-get", "add-apt-repository")
                             for call in (self.calls() if calls is None else calls)))

    def test_fresh_install_and_idempotent_rerun(self):
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        installed = self.state()["installed"]
        self.assertTrue({"ffmpeg", "pulseaudio-utils", "python3-gi", "gstreamer1.0-pipewire",
                         "pipewire", "dbus-user-session", "xdg-desktop-portal-gnome"} <= installed.keys())
        self.assertNotIn("xdg-desktop-portal-kde", installed)
        self.assertNotIn("pipewire-pulse", installed)
        self.assertTrue(os.access(self.repo / "record.sh", os.X_OK))
        self.assertEqual((self.root / "python-check").read_text(), "/usr/bin/python3")
        count = len(self.calls())
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already installed", result.stdout)
        self.assert_no_installs(self.calls()[count:])

    def test_check_missing_dependencies_is_read_only(self):
        result = self.run_setup("--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Dependencies are missing", result.stderr)
        self.assert_no_installs()
        self.assertFalse(os.access(self.repo / "record.sh", os.X_OK))

    def test_multiarch_packages_are_recognized(self):
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.state()
        state["installed"]["gstreamer1.0-plugins-base"] = ["amd64", "i386"]
        state["installed"]["dbus-user-session"] = ["all"]
        self.write_state(**state)
        count = len(self.calls())
        result = self.run_setup("--check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_no_installs(self.calls()[count:])
        state["installed"]["gstreamer1.0-plugins-base"] = ["i386"]
        self.write_state(**state)
        result = self.run_setup("--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("gstreamer1.0-plugins-base", result.stdout)

    def test_universe_is_enabled_only_if_candidates_are_missing(self):
        self.write_state(installed={}, needs_universe=True)
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.state()["universe"])
        self.assertIn(["add-apt-repository", "-y", "-n", "universe"], self.calls())
        self.assertEqual(self.calls().count(["apt-get", "update"]), 2)

    def test_apt_failure_never_reports_success(self):
        for failure in ("update", "install"):
            with self.subTest(failure=failure):
                self.write_state(installed={}, fail_apt=failure)
                result = self.run_setup()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Simulated APT failure", result.stderr)
                self.assertNotIn("Setup complete", result.stdout)

    def test_audio_only_needs_no_screen_backend_or_python(self):
        result = self.run_setup("--audio-only", XDG_CURRENT_DESKTOP="XFCE")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.state()["installed"]), {"ffmpeg", "pulseaudio-utils"})
        self.assertFalse((self.root / "python-check").exists())
        self.assertIn("--audio-only", result.stdout)

    def test_kde_selects_matching_backend(self):
        result = self.run_setup(XDG_CURRENT_DESKTOP="KDE")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("xdg-desktop-portal-kde", self.state()["installed"])
        self.assertNotIn("xdg-desktop-portal-gnome", self.state()["installed"])

    def test_unknown_desktop_rejected_without_installing(self):
        result = self.run_setup(XDG_CURRENT_DESKTOP="XFCE")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cannot select a ScreenCast backend", result.stderr)
        self.assert_no_installs()

    def test_explicit_backend_without_desktop_environment(self):
        result = self.run_setup("--desktop", "gnome", XDG_CURRENT_DESKTOP="")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unsupported_os_and_old_ubuntu_fail_before_installing(self):
        for env in ({"SETUP_TEST_OS": "debian"}, {"SETUP_TEST_VERSION": "20.04"}):
            with self.subTest(env=env):
                result = self.run_setup(**env)
                self.assertNotEqual(result.returncode, 0)
                self.assert_no_installs()

    def test_help_and_invalid_options_never_install(self):
        self.assertEqual(self.run_setup("--help", SETUP_TEST_OS="other").returncode, 0)
        for args in (("--unknown",), ("--desktop",), ("--desktop", "unsupported")):
            with self.subTest(args=args):
                self.assertNotEqual(self.run_setup(*args).returncode, 0)
        self.assert_no_installs()


if __name__ == "__main__":
    unittest.main()

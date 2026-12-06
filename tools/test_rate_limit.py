"""Retries for the weekly publish jobs only fire on a rate limit.

    python3 -m unittest tools/test_rate_limit.py
"""

import os
import subprocess
import unittest

import importlib.util

spec = importlib.util.spec_from_file_location(
    "rate_limit",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "rate_limit.py"))
rl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rl)

GRADLE_429 = (
    "Could not GET 'https://repo.maven.apache.org/maven2/com/google/code/findbugs/"
    "jsr305/3.0.2/jsr305-3.0.2.pom'. Received status code 429 from server: Too Many Requests"
)
GITHUB_403 = (
    "HTTP 403: You have exceeded a secondary rate limit. Please wait a few minutes "
    "before you try again. (https://uploads.github.com/repos/jnyer27/noaa-osmand-charts/"
    "releases/415183982/assets?name=Ncds_30_seamarks_2.obf.zip)"
)


class DetectTest(unittest.TestCase):
    def test_gradle_429_and_github_secondary_limit_are_rate_limits(self):
        self.assertTrue(rl.is_rate_limited(GRADLE_429))
        self.assertTrue(rl.is_rate_limited(GITHUB_403))
        self.assertTrue(rl.is_rate_limited("HTTP 429 Too Many Requests"))
        self.assertTrue(rl.is_rate_limited("You have exceeded a rate limit"))

    def test_a_real_failure_is_not_a_rate_limit(self):
        self.assertFalse(rl.is_rate_limited("Reference route failures:\nGalveston to Kemah"))
        self.assertFalse(rl.is_rate_limited("HTTP 403: Resource not accessible by integration"))
        # A checksum or blob URL can contain the digits 429.
        self.assertFalse(rl.is_rate_limited("sha256:a74ffa7953af16697cf166d881c681200c91b6f7b4295996"))

    def test_retry_after_and_gh_try_again_hint(self):
        self.assertEqual(rl.retry_after_seconds("Retry-After: 30\n"), 30)
        self.assertEqual(rl.retry_after_seconds("try again in 2.1s"), 3)
        self.assertIsNone(rl.retry_after_seconds(GITHUB_403))

    def test_wait_honors_the_server_hint_and_caps_it(self):
        self.assertEqual(rl.wait_seconds("Retry-After: 15", 1, base=60, cap=180), 15)
        self.assertEqual(rl.wait_seconds("Retry-After: 9999", 1, base=60, cap=180), 180)

    def test_wait_backs_off_when_the_server_gives_no_hint(self):
        self.assertEqual(rl.wait_seconds(GRADLE_429, 1, base=20, cap=50), 20)
        self.assertEqual(rl.wait_seconds(GRADLE_429, 2, base=20, cap=50), 40)
        self.assertEqual(rl.wait_seconds(GRADLE_429, 3, base=20, cap=50), 50)


class RunTest(unittest.TestCase):
    def test_retries_a_rate_limit_then_succeeds(self):
        calls = []
        waits = []

        def runner(argv):
            calls.append(argv)
            if len(calls) == 1:
                return 1, GRADLE_429
            return 0, "BUILD SUCCESSFUL"

        code = rl.run_retrying(["gradle", "test"], 4, 20, 120, sleep=waits.append, runner=runner)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(waits, [20])

    def test_does_not_retry_a_test_failure(self):
        calls = []

        def runner(argv):
            calls.append(argv)
            return 1, "BUILD FAILED\nReference route failures:\nGalveston to Kemah"

        code = rl.run_retrying(["gradle", "test"], 4, 20, 120, sleep=lambda s: calls.append(s), runner=runner)
        self.assertEqual(code, 1)
        self.assertEqual(calls, [["gradle", "test"]])

    def test_gives_up_after_the_attempt_limit(self):
        calls = []
        waits = []

        def runner(argv):
            calls.append(argv)
            return 1, GITHUB_403

        code = rl.run_retrying(["gh", "release", "upload"], 3, 60, 180, sleep=waits.append, runner=runner)
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 3)
        self.assertEqual(waits, [60, 120])


class UploadTest(unittest.TestCase):
    def test_uploads_one_file_at_a_time_and_retries_only_the_limited_one(self):
        calls = []
        sleeps = []

        def runner(argv):
            calls.append(argv)
            if argv[-2].endswith("Ncds_30_seamarks_2.obf.zip") and calls.count(argv) == 1:
                return 1, GITHUB_403
            return 0, "uploaded"

        code = rl.upload_files(
            "vector-maps",
            ["maps/Ncds_30_depth.depth.obf", "osf/Ncds_30_seamarks_2.obf.zip", "maps/catalog.json"],
            attempts=4, pause=2, base=60, cap=180, sleep=sleeps.append, runner=runner)
        self.assertEqual(code, 0)
        uploaded = [c[4] for c in calls]
        self.assertEqual(uploaded, [
            "maps/Ncds_30_depth.depth.obf",
            "osf/Ncds_30_seamarks_2.obf.zip",
            "osf/Ncds_30_seamarks_2.obf.zip",
            "maps/catalog.json",
        ])
        for call in calls:
            self.assertEqual(call[:4], ["gh", "release", "upload", "vector-maps"])
            self.assertEqual(call[-1], "--clobber")
        # Pause between files, and 60s for the one rate limit. No pause before the first file.
        self.assertEqual(sleeps, [2, 60, 2])

    def test_stops_on_a_real_upload_error(self):
        calls = []

        def runner(argv):
            calls.append(argv)
            return 1, "open packs/missing.bin: no such file"

        code = rl.upload_files("route-pack", ["packs/ncds_14.bin", "packs/catalog.json"],
                               attempts=5, pause=2, base=60, cap=180, sleep=lambda s: None, runner=runner)
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)


class CliTest(unittest.TestCase):
    def test_run_command_returns_the_child_status(self):
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rate_limit.py")
        proc = subprocess.run([sys_exe(), script, "run", "--", "python3", "-c", "import sys; sys.exit(0)"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)


def sys_exe():
    import sys
    return sys.executable


if __name__ == "__main__":
    unittest.main()

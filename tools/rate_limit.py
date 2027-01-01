#!/usr/bin/env python3
"""Bounded retries for transient errors in the weekly publish jobs.

Maven Central answered 429 while Gradle resolved jsr305 (route-pack run
47562718475, attempt 2). GitHub's upload host answered 403 "secondary rate
limit" while publishing a vector chart zip (run 47574990144). The monthly
base map publish (run 53205999523) got HTTP 500 while replacing an asset.
A real failure (a test, a missing file, a permission error) is not retried.

    python3 tools/rate_limit.py run -- gradle --no-daemon :core:test
    python3 tools/rate_limit.py run --transient -- gh release create ...
    python3 tools/rate_limit.py upload <tag> file1 file2 ...

`upload` sends one file at a time and pauses between files, so a weekly
publish does not burst a couple of hundred assets. The replace itself is
tools/publish_release_assets.py: stage under a temporary name, then swap,
so a failed upload does not delete the file already on the release.
"""

import argparse
import math
import re
import subprocess
import sys
import time

# "status code 429" is Gradle. "HTTP 429" is everyone else. A bare 429 shows
# up in checksums and blob URLs, so the digits alone are not a rate limit.
_STATUS_429 = re.compile(r"(?:status code|http)\s+429\b", re.I)
_STATUS_5XX = re.compile(r"(?:status code|http)\s+5\d\d\b", re.I)
_RETRY_AFTER = re.compile(r"retry-after:\s*(\d+)", re.I)
_TRY_AGAIN_IN = re.compile(r"try again in\s+([0-9]+(?:\.[0-9]+)?)s", re.I)
_NETWORK = (
    "connection reset",
    "connection refused",
    "connection timed out",
    "i/o timeout",
    "tls handshake timeout",
    "temporary failure in name resolution",
    "network is unreachable",
    "broken pipe",
    "unexpected eof",
    "server closed idle connection",
    "error connecting to",
    "couldn't connect to server",
    "failed to connect",
    "connection reset by peer",
)


def is_rate_limited(text):
    """True when a failed command's output is a transient 429 or a GitHub secondary limit."""
    folded = text.lower()
    if "too many requests" in folded or "secondary rate limit" in folded:
        return True
    if "rate limit" in folded and "exceeded" in folded:
        return True
    return _STATUS_429.search(text) is not None


def is_transient(text):
    """True for a rate limit, HTTP 5xx, or a network error worth retrying."""
    if is_rate_limited(text):
        return True
    if _STATUS_5XX.search(text) is not None:
        return True
    folded = text.lower()
    return any(token in folded for token in _NETWORK)


def retry_after_seconds(text):
    """Seconds from a Retry-After header or gh's 'try again in N.Ns', or None."""
    header = _RETRY_AFTER.search(text)
    if header:
        return int(header.group(1))
    hint = _TRY_AGAIN_IN.search(text)
    if hint:
        return max(1, int(math.ceil(float(hint.group(1)))))
    return None


def wait_seconds(text, attempt, base, cap):
    """How long to sleep before attempt+1. Honor a server hint, else exponential backoff."""
    hinted = retry_after_seconds(text)
    if hinted is not None:
        return min(cap, max(1, hinted))
    return min(cap, base * (2 ** (attempt - 1)))


def default_runner(argv):
    """Run argv, streaming combined output. Returns (exit code, output)."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    chunks = []
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        chunks.append(line)
    return proc.wait(), "".join(chunks)


def run_retrying(argv, attempts, base, cap, sleep=time.sleep, runner=default_runner,
                 retry_if=None):
    """Run argv. On a retryable failure, wait and try again, at most `attempts` times."""
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    check = retry_if or is_rate_limited
    code, output = 1, ""
    for attempt in range(1, attempts + 1):
        code, output = runner(argv)
        if code == 0 or not check(output) or attempt == attempts:
            return code
        delay = wait_seconds(output, attempt, base, cap)
        kind = "Transient error" if check is is_transient else "Rate limit"
        print(f"{kind}, waiting {delay}s (attempt {attempt}/{attempts})", file=sys.stderr, flush=True)
        sleep(delay)
    return code


def upload_files(tag, files, attempts, pause, base, cap, sleep=time.sleep, runner=default_runner):
    """Upload each file on its own, pausing between files, retrying transient errors.

    `attempts`, `base` and `cap` are kept so existing callers stay valid; the
    safe replace lives in publish_release_assets.
    """
    import publish_release_assets as pub
    return pub.upload_files(tag, files, pause=pause, sleep=sleep)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Retry a command or release upload when a rate limit hits.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="run a command, retrying only a rate-limit failure")
    run.add_argument("--attempts", type=int, default=4)
    run.add_argument("--base", type=int, default=20, help="backoff start, seconds")
    run.add_argument("--cap", type=int, default=120, help="longest single wait, seconds")
    run.add_argument("--transient", action="store_true",
                     help="also retry HTTP 5xx and network errors, not only a rate limit")
    run.add_argument("command", nargs=argparse.REMAINDER)

    up = sub.add_parser("upload", help="gh release upload one file at a time, with a pause and retries")
    up.add_argument("--attempts", type=int, default=5)
    up.add_argument("--pause", type=float, default=2, help="seconds between files")
    up.add_argument("--base", type=int, default=60)
    up.add_argument("--cap", type=int, default=180)
    up.add_argument("tag")
    up.add_argument("files", nargs="+")

    args = ap.parse_args(argv)
    if args.cmd == "run":
        command = args.command
        if command[:1] == ["--"]:
            command = command[1:]
        if not command:
            ap.error("run needs a command")
        retry_if = is_transient if args.transient else is_rate_limited
        return run_retrying(command, args.attempts, args.base, args.cap, retry_if=retry_if)
    return upload_files(args.tag, args.files, args.attempts, args.pause, args.base, args.cap)


if __name__ == "__main__":
    sys.exit(main())

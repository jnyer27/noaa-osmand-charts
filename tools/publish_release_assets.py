#!/usr/bin/env python3
"""Publish GitHub release assets without leaving a file missing.

`gh release upload --clobber` deletes the existing asset before the new bytes
go up. On 2027-01-01 the monthly base map publish (run 53205999523) got
HTTP 500 on that delete and stopped, so Ncds_04/06/11/12/13_basemap.pmtiles
were gone while catalog.json still listed them.

This uploads a replacement under a temporary name, checks size and the
release digest (sha256), then swaps it in. A failure leaves the previous
file in place. Uploads retry transient errors (HTTP 5xx, 429, GitHub's
secondary rate limit, network errors), continue past one failed file, retry
those failures, and exit with the names that still failed.

    python3 tools/publish_release_assets.py upload <tag> file [file ...]
    python3 tools/publish_release_assets.py verify <tag> file [file ...]
    python3 tools/publish_release_assets.py verify-catalog <tag> catalog.json
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rate_limit as rl

UPLOADING = ".uploading"


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def digest_hex(digest):
    """Hex from GitHub's 'sha256:...' digest, or None."""
    if not digest:
        return None
    text = str(digest)
    if text.lower().startswith("sha256:"):
        return text.split(":", 1)[1].lower()
    return text.lower()


_ASSET_ID = re.compile(r"/releases/assets/(\d+)\b")


def default_gh(argv):
    """Run gh, capturing output. Listing a release dumps every asset."""
    proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if proc.returncode != 0 and proc.stdout:
        sys.stderr.write(proc.stdout)
        if not proc.stdout.endswith("\n"):
            sys.stderr.write("\n")
    return proc.returncode, proc.stdout or ""


def numeric_asset_id(asset):
    """REST asset id. `gh release view --json assets` gives a GraphQL node id."""
    raw = asset.get("id")
    if isinstance(raw, int) or (isinstance(raw, str) and raw.isdigit()):
        return str(raw)
    for key in ("apiUrl", "url"):
        match = _ASSET_ID.search(str(asset.get(key) or ""))
        if match:
            return match.group(1)
    raise RuntimeError(f"asset {asset.get('name')} has no numeric id")


class Release:
    """One GitHub release, with injectable gh/list helpers for tests."""

    def __init__(self, tag, repo=None, runner=None, lister=None, sleep=time.sleep):
        self.tag = tag
        self.repo = repo or os.environ.get("GITHUB_REPOSITORY") or os.environ.get("GH_REPO")
        self.runner = runner or default_gh
        self.lister = lister
        self.sleep = sleep
        self._assets = None

    def gh(self, args, attempts=5, base=20, cap=180):
        argv = ["gh"] + list(args)
        last = (1, "")
        for attempt in range(1, attempts + 1):
            code, output = self.runner(argv)
            last = (code, output)
            if code == 0 or not rl.is_transient(output) or attempt == attempts:
                return last
            delay = rl.wait_seconds(output, attempt, base, cap)
            print(f"Transient error, waiting {delay}s (attempt {attempt}/{attempts})",
                  file=sys.stderr, flush=True)
            self.sleep(delay)
        return last

    def assets(self, refresh=False):
        if self._assets is not None and not refresh:
            return self._assets
        if self.lister is not None:
            self._assets = {a["name"]: a for a in self.lister()}
            return self._assets
        code, output = self.gh(["release", "view", self.tag, "--json", "assets"])
        if code != 0:
            raise RuntimeError(f"could not list assets of {self.tag}: {output.strip()}")
        data = json.loads(output)
        self._assets = {a["name"]: a for a in data.get("assets", [])}
        return self._assets

    def repo_slug(self):
        if self.repo:
            return self.repo
        code, output = self.gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"])
        if code != 0:
            raise RuntimeError(f"could not read the repository name: {output.strip()}")
        self.repo = output.strip()
        return self.repo

    def delete_asset(self, asset):
        asset_id = numeric_asset_id(asset)
        code, output = self.gh([
            "api", "--method", "DELETE",
            f"repos/{self.repo_slug()}/releases/assets/{asset_id}",
        ])
        self._assets = None
        return code, output

    def rename_asset(self, asset, new_name):
        asset_id = numeric_asset_id(asset)
        code, output = self.gh([
            "api", "--method", "PATCH",
            f"repos/{self.repo_slug()}/releases/assets/{asset_id}",
            "-f", f"name={new_name}",
        ])
        self._assets = None
        return code, output

    def upload_path(self, path):
        return self.gh(["release", "upload", self.tag, path])


def matches(asset, size, sha):
    if asset is None:
        return False
    if int(asset.get("size") or -1) != int(size):
        return False
    got = digest_hex(asset.get("digest"))
    if got and sha and got != sha.lower():
        return False
    return True


def upload_one(release, path, workdir):
    """Put path on the release. Returns None on success, else an error string."""
    name = os.path.basename(path)
    size = os.path.getsize(path)
    sha = sha256_file(path)
    assets = release.assets(refresh=True)
    live = assets.get(name)
    if matches(live, size, sha) and live.get("state", "uploaded") == "uploaded":
        print(f"{name}: already on the release ({size} bytes)")
        return None

    # No live file: upload under the real name. A failure leaves it absent,
    # which is the state before this publish.
    if live is None:
        code, output = release.upload_path(path)
        if code != 0:
            return f"{name}: upload failed: {output.strip() or code}"
        assets = release.assets(refresh=True)
        if not matches(assets.get(name), size, sha):
            return f"{name}: uploaded but size/sha256 on the release do not match"
        print(f"{name}: uploaded ({size} bytes)")
        return None

    # Live file exists: never clobber it. Stage the new bytes beside it.
    tmp_name = name + UPLOADING
    leftover = assets.get(tmp_name)
    if leftover is not None:
        code, output = release.delete_asset(leftover)
        if code != 0:
            return f"{name}: could not remove leftover {tmp_name}: {output.strip() or code}"

    tmp_path = os.path.join(workdir, tmp_name)
    try:
        os.link(path, tmp_path)
    except OSError:
        shutil.copy2(path, tmp_path)
    try:
        code, output = release.upload_path(tmp_path)
        if code != 0:
            return f"{name}: staging upload failed, previous file kept: {output.strip() or code}"
        assets = release.assets(refresh=True)
        staged = assets.get(tmp_name)
        if not matches(staged, size, sha):
            return f"{name}: staged file size/sha256 do not match, previous file kept"
        code, output = release.delete_asset(assets[name])
        if code != 0:
            return f"{name}: could not remove the previous file after staging: {output.strip() or code}"
        assets = release.assets(refresh=True)
        staged = assets.get(tmp_name)
        if staged is None:
            # Previous file is gone and the staged name vanished: put the bytes back.
            code, output = release.upload_path(path)
            if code != 0:
                return f"{name}: previous file removed and recovery upload failed: {output.strip() or code}"
        else:
            code, output = release.rename_asset(staged, name)
            if code != 0:
                rec_code, rec_out = release.upload_path(path)
                if rec_code != 0:
                    return (f"{name}: rename failed ({output.strip() or code}) and "
                            f"recovery upload failed: {rec_out.strip() or rec_code}")
        assets = release.assets(refresh=True)
        if not matches(assets.get(name), size, sha):
            return f"{name}: swap finished but size/sha256 on the release do not match"
        leftover = assets.get(tmp_name)
        if leftover is not None:
            release.delete_asset(leftover)
        print(f"{name}: replaced ({size} bytes)")
        return None
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def upload_files(tag, files, pause=2, sleep=time.sleep, release=None):
    """Upload each file. Continue after a failure, retry those, then report."""
    rel = release or Release(tag, sleep=sleep)
    failed = []
    with tempfile.TemporaryDirectory(prefix="publish-assets-") as workdir:
        for index, path in enumerate(files):
            if index and pause:
                sleep(pause)
            if not os.path.isfile(path):
                failed.append((path, f"{path}: no such file"))
                print(failed[-1][1], file=sys.stderr)
                continue
            err = upload_one(rel, path, workdir)
            if err:
                failed.append((path, err))
                print(err, file=sys.stderr)
        if failed:
            print(f"Retrying {len(failed)} failed upload(s)", file=sys.stderr)
            still = []
            for path, _prev in failed:
                if pause:
                    sleep(pause)
                if not os.path.isfile(path):
                    still.append((path, f"{path}: no such file"))
                    continue
                err = upload_one(rel, path, workdir)
                if err:
                    still.append((path, err))
                    print(err, file=sys.stderr)
            failed = still
    if failed:
        print("Upload failed for:", file=sys.stderr)
        for _path, err in failed:
            print(f"  {err}", file=sys.stderr)
        return 1
    return 0


def verify_files(tag, files, release=None):
    rel = release or Release(tag)
    assets = rel.assets(refresh=True)
    bad = []
    for path in files:
        name = os.path.basename(path)
        if not os.path.isfile(path):
            bad.append(f"{name}: local file missing")
            continue
        size = os.path.getsize(path)
        sha = sha256_file(path)
        asset = assets.get(name)
        if asset is None:
            bad.append(f"{name}: not on the {tag} release")
        elif not matches(asset, size, sha):
            bad.append(
                f"{name}: release size {asset.get('size')} digest {asset.get('digest')} "
                f"!= local {size} sha256:{sha}")
        else:
            print(f"{name}: matches the release")
    if bad:
        print("Release verification failed:", file=sys.stderr)
        for line in bad:
            print(f"  {line}", file=sys.stderr)
        return 1
    return 0


def catalog_entries(catalog):
    """Yield (file, size, sha256) for every download the catalog names."""
    if "areas" in catalog:
        for area in catalog["areas"]:
            yield area["file"], area["size"], area.get("sha256")
        return
    for region in catalog.get("regions", []):
        for item in region.get("files") or []:
            yield item["file"], item["size"], item.get("sha256")
            if item.get("osmand_zip"):
                yield item["osmand_zip"], item.get("osmand_zip_size"), None
        for key in ("tiles", "basemap"):
            item = region.get(key)
            if item:
                yield item["file"], item["size"], item.get("sha256")


def verify_catalog(tag, catalog_path, release=None):
    rel = release or Release(tag)
    with open(catalog_path) as fh:
        catalog = json.load(fh)
    assets = rel.assets(refresh=True)
    bad = []
    seen = set()
    for name, size, sha in catalog_entries(catalog):
        if name in seen:
            continue
        seen.add(name)
        asset = assets.get(name)
        if asset is None:
            bad.append(f"{name}: catalog lists it, release does not have it")
            continue
        if size is not None and int(asset.get("size") or -1) != int(size):
            bad.append(f"{name}: catalog size {size}, release size {asset.get('size')}")
            continue
        got = digest_hex(asset.get("digest"))
        if sha and got and got != sha.lower():
            bad.append(f"{name}: catalog sha256 {sha[:12]}..., release digest {got[:12]}...")
            continue
        print(f"{name}: catalog matches the release")
    if "catalog.json" not in assets:
        bad.append("catalog.json: not on the release")
    if bad:
        print(f"Catalog check failed for {tag}:", file=sys.stderr)
        for line in bad:
            print(f"  {line}", file=sys.stderr)
        return 1
    print(f"{tag}: {len(seen)} catalog files match the release")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Publish and verify GitHub release assets.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    up = sub.add_parser("upload", help="upload files safely, retrying transient errors")
    up.add_argument("--pause", type=float, default=2)
    up.add_argument("tag")
    up.add_argument("files", nargs="+")

    ver = sub.add_parser("verify", help="check local files against the release size and sha256")
    ver.add_argument("tag")
    ver.add_argument("files", nargs="+")

    cat = sub.add_parser("verify-catalog", help="check every catalog file exists on the release")
    cat.add_argument("tag")
    cat.add_argument("catalog")

    args = ap.parse_args(argv)
    if args.cmd == "upload":
        return upload_files(args.tag, args.files, pause=args.pause)
    if args.cmd == "verify":
        return verify_files(args.tag, args.files)
    return verify_catalog(args.tag, args.catalog)


if __name__ == "__main__":
    sys.exit(main())

"""Safe release uploads keep the previous file when a replace fails.

    python3 -m unittest tools/test_publish_release_assets.py
"""

import hashlib
import json
import os
import tempfile
import unittest

import importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pub = load("publish_release_assets")
rl = load("rate_limit")

HTTP_500 = (
    "HTTP 500 (https://api.github.com/repos/jnyer27/noaa-osmand-charts/"
    "releases/assets/822467582)"
)


def digest_of(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


class FakeRelease:
    """In-memory stand-in for publish_release_assets.Release."""

    def __init__(self, assets=None, fail_upload=None, fail_delete=None):
        self.tag = "vector-maps"
        self.store = {}
        self.next_id = 1
        self.fail_upload = fail_upload or {}
        self.fail_delete = fail_delete or set()
        self.uploads = []
        for name, data in (assets or {}).items():
            self._put(name, data)

    def _put(self, name, data):
        self.store[name] = {
            "id": self.next_id,
            "name": name,
            "size": len(data),
            "digest": digest_of(data),
            "state": "uploaded",
            "data": data,
        }
        self.next_id += 1

    def assets(self, refresh=False):
        return {k: dict(v) for k, v in self.store.items()}

    def upload_path(self, path):
        name = os.path.basename(path)
        self.uploads.append(name)
        left = self.fail_upload.get(name, 0)
        if left:
            self.fail_upload[name] = left - 1
            return 1, HTTP_500
        with open(path, "rb") as fh:
            data = fh.read()
        if name in self.store:
            return 1, f"HTTP 422: Release asset already exists: {name}"
        self._put(name, data)
        return 0, "uploaded"

    def delete_asset(self, asset):
        name = asset["name"]
        if name in self.fail_delete:
            return 1, HTTP_500
        self.store.pop(name, None)
        return 0, ""

    def rename_asset(self, asset, new_name):
        cur = self.store.pop(asset["name"])
        cur["name"] = new_name
        self.store[new_name] = cur
        return 0, ""


class AssetIdTest(unittest.TestCase):
    def test_graphql_node_id_is_not_used_for_the_rest_api(self):
        asset = {
            "name": "Ncds_04_basemap.pmtiles",
            "id": "RA_kwDOVFA5-M42TB2Y",
            "apiUrl": "https://api.github.com/repos/jnyer27/noaa-osmand-charts/releases/assets/910957976",
        }
        self.assertEqual(pub.numeric_asset_id(asset), "910957976")

    def test_numeric_id_is_kept(self):
        self.assertEqual(pub.numeric_asset_id({"name": "a", "id": 12}), "12")


class TransientTest(unittest.TestCase):
    def test_http_500_and_network_errors_are_transient(self):
        self.assertTrue(rl.is_transient(HTTP_500))
        self.assertTrue(rl.is_transient("HTTP 502 Bad Gateway"))
        self.assertTrue(rl.is_transient("HTTP 503"))
        self.assertTrue(rl.is_transient("connection reset by peer"))
        self.assertTrue(rl.is_rate_limited("HTTP 429 Too Many Requests"))
        self.assertTrue(rl.is_transient("HTTP 429 Too Many Requests"))

    def test_a_permission_error_is_not_transient(self):
        self.assertFalse(rl.is_transient("HTTP 403: Resource not accessible by integration"))
        self.assertFalse(rl.is_transient("open packs/missing.bin: no such file"))
        self.assertFalse(rl.is_transient("sha256:a74ffa7953af16697cf166d881c681200c91b6f7b4295996"))


class UploadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, data):
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def test_new_file_uploads_under_its_own_name(self):
        path = self.write("Ncds_04_basemap.pmtiles", b"new-04")
        rel = FakeRelease()
        code = pub.upload_files("vector-maps", [path], pause=0, sleep=lambda s: None, release=rel)
        self.assertEqual(code, 0)
        self.assertEqual(rel.uploads, ["Ncds_04_basemap.pmtiles"])
        self.assertIn("Ncds_04_basemap.pmtiles", rel.store)
        self.assertEqual(rel.store["Ncds_04_basemap.pmtiles"]["data"], b"new-04")

    def test_replace_stages_then_swaps_and_keeps_the_old_file_if_staging_fails(self):
        path = self.write("Ncds_04_basemap.pmtiles", b"new-04")
        rel = FakeRelease(
            assets={"Ncds_04_basemap.pmtiles": b"old-04"},
            fail_upload={"Ncds_04_basemap.pmtiles.uploading": 99},
        )
        code = pub.upload_files("vector-maps", [path], pause=0, sleep=lambda s: None, release=rel)
        self.assertEqual(code, 1)
        self.assertEqual(rel.store["Ncds_04_basemap.pmtiles"]["data"], b"old-04")
        self.assertNotIn("Ncds_04_basemap.pmtiles.uploading", rel.store)

    def test_replace_succeeds_without_clobber(self):
        path = self.write("Ncds_06_basemap.pmtiles", b"new-06")
        rel = FakeRelease(assets={"Ncds_06_basemap.pmtiles": b"old-06"})
        code = pub.upload_files("vector-maps", [path], pause=0, sleep=lambda s: None, release=rel)
        self.assertEqual(code, 0)
        self.assertEqual(rel.uploads, ["Ncds_06_basemap.pmtiles.uploading"])
        self.assertEqual(rel.store["Ncds_06_basemap.pmtiles"]["data"], b"new-06")
        self.assertNotIn("Ncds_06_basemap.pmtiles.uploading", rel.store)

    def test_continues_past_one_failure_then_retries(self):
        a = self.write("a.bin", b"aaa")
        b = self.write("b.bin", b"bbb")
        rel = FakeRelease(fail_upload={"a.bin": 1})
        code = pub.upload_files("route-pack", [a, b], pause=0, sleep=lambda s: None, release=rel)
        self.assertEqual(code, 0)
        self.assertEqual(rel.store["a.bin"]["data"], b"aaa")
        self.assertEqual(rel.store["b.bin"]["data"], b"bbb")
        # First pass: a fails, b succeeds. Second pass retries a.
        self.assertEqual(rel.uploads, ["a.bin", "b.bin", "a.bin"])

    def test_skips_a_file_already_on_the_release_with_the_same_digest(self):
        path = self.write("ncds_04.bin", b"pack")
        rel = FakeRelease(assets={"ncds_04.bin": b"pack"})
        code = pub.upload_files("route-pack", [path], pause=0, sleep=lambda s: None, release=rel)
        self.assertEqual(code, 0)
        self.assertEqual(rel.uploads, [])


class VerifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_verify_catalog_fails_when_a_listed_basemap_is_missing(self):
        catalog = {
            "version": 1,
            "regions": [{
                "ncds": "04",
                "files": [{"file": "Ncds_04_depth.depth.obf", "size": 3, "sha256": hashlib.sha256(b"obf").hexdigest()}],
                "basemap": {"file": "Ncds_04_basemap.pmtiles", "size": 4,
                            "sha256": hashlib.sha256(b"base").hexdigest()},
            }],
        }
        path = os.path.join(self.tmp.name, "catalog.json")
        with open(path, "w") as fh:
            json.dump(catalog, fh)
        rel = FakeRelease(assets={
            "catalog.json": b"{}",
            "Ncds_04_depth.depth.obf": b"obf",
        })
        self.assertEqual(pub.verify_catalog("vector-maps", path, release=rel), 1)

    def test_verify_catalog_passes_when_size_and_digest_match(self):
        catalog = {
            "areas": [{
                "file": "ncds_04.bin",
                "size": 4,
                "sha256": hashlib.sha256(b"pack").hexdigest(),
            }],
        }
        path = os.path.join(self.tmp.name, "catalog.json")
        with open(path, "w") as fh:
            json.dump(catalog, fh)
        rel = FakeRelease(assets={"catalog.json": b"{}", "ncds_04.bin": b"pack"})
        self.assertEqual(pub.verify_catalog("route-pack", path, release=rel), 0)

    def test_verify_files_compares_local_bytes_to_the_release(self):
        path = os.path.join(self.tmp.name, "ncds_04.bin")
        with open(path, "wb") as fh:
            fh.write(b"pack")
        rel = FakeRelease(assets={"ncds_04.bin": b"pack"})
        self.assertEqual(pub.verify_files("route-pack", [path], release=rel), 0)
        rel.store["ncds_04.bin"]["size"] = 1
        self.assertEqual(pub.verify_files("route-pack", [path], release=rel), 1)


if __name__ == "__main__":
    unittest.main()

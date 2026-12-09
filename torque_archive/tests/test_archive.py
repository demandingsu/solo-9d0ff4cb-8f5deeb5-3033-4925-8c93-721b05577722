"""End-to-end self tests: parser branches, transcode, readback, Flask flows."""

from __future__ import annotations

import io
import os
import shutil
import struct
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.app import create_app  # noqa: E402
from app.format import HEADER_SIZE, MAGIC  # noqa: E402
from app.parser import analyze  # noqa: E402
from app.readback import verify_new_package  # noqa: E402
from app.transcode import transcode_to_le  # noqa: E402

SAMPLES = os.path.join(ROOT, "tests", "samples")
LE = struct.Struct("<Qii")
BE = struct.Struct(">Qii")


class ParserBranchTests(unittest.TestCase):
    def analyze(self, name):
        return analyze(os.path.join(SAMPLES, name))

    def test_01_le_only(self):
        r = self.analyze("01_good_le_only.trq")
        self.assertTrue(r["ok"], r.get("reason"))
        self.assertEqual(r["decision"], "auto_le")
        self.assertTrue(r["interpretations"]["le"]["valid"])
        self.assertFalse(r["interpretations"]["be"]["valid"])

    def test_02_be_only(self):
        r = self.analyze("02_good_be_only.trq")
        self.assertTrue(r["ok"], r.get("reason"))
        self.assertEqual(r["decision"], "auto_be")
        self.assertTrue(r["interpretations"]["be"]["valid"])
        self.assertFalse(r["interpretations"]["le"]["valid"])
        self.assertEqual(
            r["interpretations"]["le"]["first_error"]["kind"], "torque_out_of_range"
        )

    def test_03_both_identical(self):
        r = self.analyze("03_both_valid_identical.trq")
        self.assertTrue(r["ok"])
        self.assertEqual(r["decision"], "auto_le")
        self.assertIsNone(r["first_diff"])

    def test_04_ambiguous(self):
        r = self.analyze("04_ambiguous_both_valid.trq")
        self.assertTrue(r["ok"])
        self.assertEqual(r["decision"], "ambiguous")
        self.assertIsNotNone(r["first_diff"])
        self.assertTrue(r["interpretations"]["le"]["valid"])
        self.assertTrue(r["interpretations"]["be"]["valid"])

    def test_05_both_invalid(self):
        r = self.analyze("05_both_invalid.trq")
        self.assertTrue(r["ok"])
        self.assertEqual(r["decision"], "reject")
        self.assertFalse(r["interpretations"]["le"]["valid"])
        self.assertFalse(r["interpretations"]["be"]["valid"])

    def test_06_bad_magic(self):
        r = self.analyze("06_bad_magic.trq")
        self.assertFalse(r["ok"])
        self.assertIn("bad magic", r["reason"])

    def test_07_bad_block_len(self):
        r = self.analyze("07_bad_block_len.trq")
        self.assertFalse(r["ok"])
        self.assertIn("bad block length", r["reason"])

    def test_08_truncated(self):
        r = self.analyze("08_truncated.trq")
        self.assertFalse(r["ok"])
        self.assertIn("truncated", r["reason"])

    def test_09_bad_crc(self):
        r = self.analyze("09_bad_crc.trq")
        self.assertFalse(r["ok"])
        self.assertIn("CRC", r["reason"])

    def test_10_last_block_eliminates_be(self):
        r = self.analyze("10_last_block_eliminates_be.trq")
        self.assertTrue(r["ok"], r.get("reason"))
        self.assertEqual(r["decision"], "auto_le")
        be_err = r["interpretations"]["be"]["first_error"]
        self.assertEqual(be_err["block_index"], 1)  # failure inside last block
        self.assertEqual(be_err["kind"], "torque_out_of_range")
        self.assertTrue(r["interpretations"]["le"]["valid"])


class TranscodeReadbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="trq-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _source_samples(self, src: str, endian: str, n: int):
        st = LE if endian == "le" else BE
        out = []
        with open(src, "rb") as f:
            f.seek(HEADER_SIZE)
            import struct as _s
            while len(out) < n:
                head = f.read(24)
                if len(head) < 24:
                    break
                count = int(head[8:16])
                payload = f.read(count * 16)
                for i in range(count):
                    out.append(list(st.unpack_from(payload, i * 16))[:2])
        return out[:n]

    def test_be_source_round_trips_be_values_as_le(self):
        src = os.path.join(SAMPLES, "02_good_be_only.trq")
        dst = os.path.join(self.tmp, "out.trq")
        transcode_to_le(src, dst, source_endian="be")
        rb = verify_new_package(dst)
        self.assertEqual(rb["header"]["endian_mark"], "LE")
        want = self._source_samples(src, "be", 5)
        self.assertEqual(rb["head_samples"], want)
        # File itself parses as valid LE.
        again = analyze(dst)
        self.assertTrue(again["ok"])
        self.assertTrue(again["interpretations"]["le"]["valid"])

    def test_ambiguous_choice_le_vs_be(self):
        src = os.path.join(SAMPLES, "04_ambiguous_both_valid.trq")
        for choice, st in (("le", LE), ("be", BE)):
            dst = os.path.join(self.tmp, f"{choice}.trq")
            transcode_to_le(src, dst, source_endian=choice)
            rb = verify_new_package(dst, tail_n=4)
            want = self._source_samples(src, choice, 4)
            self.assertEqual(rb["head_samples"][:4], want)

    def test_le_source_payload_samples_unchanged(self):
        src = os.path.join(SAMPLES, "01_good_le_only.trq")
        dst = os.path.join(self.tmp, "out.trq")
        transcode_to_le(src, dst, source_endian="le")
        # Framing preserved block-for-block; every LE sample value identical.
        self.assertEqual(
            self._source_samples(src, "le", 10_000),
            self._source_samples(dst, "le", 10_000),
        )
        rb = verify_new_package(dst)
        self.assertEqual(rb["header"]["endian_mark"], "LE")


class FlaskFlowTests(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.mkdtemp(prefix="trq-data-")
        self.app = create_app(self.data)
        self.client = self.app.test_client()

    def tearDown(self):
        shutil.rmtree(self.data, ignore_errors=True)

    def _upload(self, name):
        with open(os.path.join(SAMPLES, name), "rb") as f:
            data = f.read()
        return self.client.post(
            "/upload",
            data={"package": (io.BytesIO(data), name)},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

    def test_full_lifecycle(self):
        # No package initially.
        self.assertEqual(self.client.get("/download/current").status_code, 404)

        # Bad magic rejected.
        resp = self._upload("06_bad_magic.trq")
        self.assertIn("拒收".encode(), resp.data)
        self.assertEqual(self.client.get("/download/current").status_code, 404)

        # Good LE-only upload becomes current package.
        resp = self._upload("01_good_le_only.trq")
        self.assertEqual(resp.status_code, 200)
        dl = self.client.get("/download/current")
        self.assertEqual(dl.status_code, 200)
        pkg = dl.data
        self.assertEqual(pkg[0:4], MAGIC)
        self.assertEqual(pkg[4:8], b"LE  ")
        # The produced package itself re-verifies.
        saved = os.path.join(self.data, "check.trq")
        with open(saved, "wb") as f:
            f.write(pkg)
        r = analyze(saved)
        self.assertTrue(r["ok"])
        self.assertTrue(r["interpretations"]["le"]["valid"])

        # Subsequent corrupt uploads must not dislodge the good package.
        for bad in ("07_bad_block_len.trq", "08_truncated.trq",
                    "09_bad_crc.trq", "05_both_invalid.trq"):
            resp = self._upload(bad)
            self.assertIn("拒收".encode(), resp.data, bad)
        dl2 = self.client.get("/download/current")
        self.assertEqual(dl2.status_code, 200)
        self.assertEqual(dl2.data, pkg)  # last good package still served

    def test_ambiguous_requires_choice_then_produces_selected_values(self):
        resp = self._upload("04_ambiguous_both_valid.trq")
        self.assertEqual(resp.status_code, 200)
        # Not promoted yet.
        page = self.client.get("/").data
        self.assertIn("待技师裁定".encode(), page)

        token = None
        with self.app.app_context():
            from flask import url_for  # noqa
        # Discover pending token from storage.
        store = self.app.config["STORE"]
        pending = store.list_pending()
        self.assertEqual(len(pending), 1)
        token = pending[0]["token"]

        detail = self.client.get(f"/pending/{token}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn("首处差异".encode(), detail.data)

        # Decide BE.
        resp = self.client.post(
            f"/pending/{token}/decide",
            data={"endian": "be"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(store.list_pending(), [])

        dl = self.client.get("/download/current")
        self.assertEqual(dl.status_code, 200)
        out = os.path.join(self.data, "chosen.trq")
        with open(out, "wb") as f:
            f.write(dl.data)
        rb = verify_new_package(out)
        # Head samples must equal the BE reading of the source.
        src = os.path.join(SAMPLES, "04_ambiguous_both_valid.trq")
        with open(src, "rb") as f:
            f.seek(HEADER_SIZE)
            head = f.read(24)
            count = int(head[8:16])
            payload = f.read(count * 16)
        be_values = [list(BE.unpack_from(payload, i * 16))[:2]
                     for i in range(count)]
        # Readback head crosses blocks; compare against the source's first block.
        self.assertEqual(rb["head_samples"][:count], be_values)
        self.assertNotEqual(
            rb["head_samples"][:count],
            [list(LE.unpack_from(payload, i * 16))[:2] for i in range(count)],
        )

        # A later good LE upload is accepted normally (recovery after choice).
        resp = self._upload("03_both_valid_identical.trq")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.client.get("/download/current").status_code, 200)

    def test_bad_choice_rejected(self):
        self._upload("04_ambiguous_both_valid.trq")
        store = self.app.config["STORE"]
        token = store.list_pending()[0]["token"]
        resp = self.client.post(
            f"/pending/{token}/decide", data={"endian": "weird"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(store.list_pending()), 1)

    def test_metrics_endpoint(self):
        self._upload("01_good_le_only.trq")
        m = self.client.get("/api/metrics").get_json()
        self.assertIn("last_analysis_seconds", m)
        self.assertGreaterEqual(m["temp_disk_peak_bytes"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

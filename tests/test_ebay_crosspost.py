#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit & mocked HTTP tests for ebay_crosspost.py (strictly isolated in /tmp; zero live eBay calls)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ebay_crosspost as ec


def _make_fake_png(width: int = 800, height: int = 600, extra: bytes = b"A") -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + extra * 32


def _make_fake_jpeg(width: int = 800, height: int = 600) -> bytes:
    # Minimal valid SOI + SOF0 segment + EOI
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8" + sof0 + b"\xff\xd9"


def _make_fake_webp_vp8l(width: int = 800, height: int = 600) -> bytes:
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    payload = b"\x2f" + struct.pack("<I", bits) + b"\x00" * 8
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8L" + struct.pack("<I", len(payload)) + payload


def _make_fake_webp_vp8x(width: int = 1200, height: int = 900) -> bytes:
    payload = b"\x00\x00\x00\x00" + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8X" + struct.pack("<I", len(payload)) + payload


class TestEbayCrosspost(unittest.TestCase):
    def test_mocked_oauth_refresh_and_http_retry_backoff(self) -> None:
        calls: list[dict] = []

        class MockEbayAuthHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                pass

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(n).decode("utf-8")
                calls.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": raw})
                # Simulate transient 429 on first call, 503 on second, 200 on third
                if len(calls) == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "0")
                    self.end_headers()
                    self.wfile.write(b'{"error":"rate_limited"}')
                    return
                if len(calls) == 2:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b'{"error":"unavailable"}')
                    return
                payload = json.dumps({"access_token": "tok_refreshed_123", "expires_in": 7200}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                calls.append({"path": self.path, "method": "GET"})
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"invalid_token"}')

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockEbayAuthHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            fake_ep = {"auth_web": base, "api": base, "apim": base, "itm_web": base}
            with mock.patch.dict(os.environ, {
                "EBAY_CLIENT_ID": "test_client",
                "EBAY_CLIENT_SECRET": "test_secret",
                "EBAY_REFRESH_TOKEN": "test_refresh",
                "EBAY_ACCESS_TOKEN": "",
            }, clear=False), \
                 mock.patch.object(ec, "endpoints", return_value=fake_ep), \
                 mock.patch.object(ec.time, "sleep", return_value=None):
                tok = ec.refresh_access_token(sandbox=True)

            self.assertEqual(tok, "tok_refreshed_123")
            self.assertEqual(len(calls), 3)
            self.assertTrue(calls[0]["auth"].startswith("Basic "))
            self.assertIn("grant_type=refresh_token", calls[0]["body"])

            # Non-retryable 401 fails fast on first attempt with EbayAPIError
            calls.clear()
            with self.assertRaises(ec.EbayAPIError) as err_ctx:
                ec.http_json("GET", f"{base}/sell/inventory/v1/offer", headers={}, retries=3, backoff_base=0.01)
            self.assertEqual(err_ctx.exception.status, 401)
            self.assertEqual(len(calls), 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_fee_and_net_margin_calculation(self) -> None:
        # Standard item > $10 ($0.40 fixed fee + 13.25% FVF)
        econ = ec.calculate_ebay_fees_and_margin(
            100.0,
            fee_rate=0.1325,
            ad_rate_pct=2.0,
            shipping_cost=10.0,
            buyer_shipping=0.0,
            cost_basis=40.0,
        )
        self.assertEqual(econ["fixed_fee"], 0.40)
        self.assertEqual(econ["final_value_fee"], 13.65)
        self.assertEqual(econ["promoted_ad_fee"], 2.00)
        self.assertEqual(econ["total_fees"], 15.65)
        self.assertEqual(econ["net_payout"], 74.35)
        self.assertEqual(econ["net_profit"], 34.35)
        self.assertEqual(econ["net_margin_pct"], 34.35)
        self.assertAlmostEqual(econ["roi_pct"], 85.88, places=2)
        self.assertGreater(econ["breakeven_price"], 55.0)

        # Low-price item <= $10 uses $0.30 fixed fee
        low = ec.calculate_ebay_fees_and_margin(8.0)
        self.assertEqual(low["fixed_fee"], 0.30)

        # Rejects non-finite / negative / boolean values
        with self.assertRaises(ValueError):
            ec.calculate_ebay_fees_and_margin(float("nan"))
        with self.assertRaises(ValueError):
            ec.calculate_ebay_fees_and_margin(-5.0)
        with self.assertRaises(ValueError):
            ec.calculate_ebay_fees_and_margin(True)  # type: ignore[arg-type]

    def test_photo_validation_magic_bytes_dims_and_duplicates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ebay_ph_") as td:
            tdp = Path(td)
            good_img = tdp / "front.png"
            good_img.write_bytes(_make_fake_png(1200, 900, b"1"))
            dup_img = tdp / "front_copy.png"
            dup_img.write_bytes(good_img.read_bytes())
            small_img = tdp / "tiny.png"
            small_img.write_bytes(_make_fake_png(200, 150, b"2"))
            corrupt_img = tdp / "bad.jpg"
            corrupt_img.write_bytes(b"NOT AN IMAGE FILE AT ALL 1234567890")

            rep_ok = ec.validate_listing_photos([str(good_img), "https://i.ebayimg.com/images/g/abc/s-l1600.jpg"])
            self.assertTrue(rep_ok["ok"])
            self.assertEqual(rep_ok["errors"], [])
            self.assertEqual(rep_ok["warnings"], [])

            rep_warn = ec.validate_listing_photos([str(good_img), str(dup_img), str(small_img), "http://insecure.example/a.jpg"])
            self.assertTrue(rep_warn["ok"])
            self.assertTrue(any("duplicate image" in w for w in rep_warn["warnings"]))
            self.assertTrue(any("longest side" in w for w in rep_warn["warnings"]))
            self.assertTrue(any("plain http://" in w for w in rep_warn["warnings"]))

            rep_bad = ec.validate_listing_photos([str(corrupt_img), str(tdp / "missing.jpg"), "file:///etc/passwd"])
            self.assertFalse(rep_bad["ok"])
            self.assertGreaterEqual(len(rep_bad["errors"]), 3)

            # Cycle 2 image parser regressions: truncated JPEG without SOF, 0x0 PNG, 10x10 WebP, valid JPEG & VP8X WebP
            trunc_jpg = tdp / "trunc.jpg"
            trunc_jpg.write_bytes(b"\xff\xd8" + b"\x00" * 40)
            zero_png = tdp / "zero.png"
            zero_png.write_bytes(_make_fake_png(0, 0))
            tiny_webp = tdp / "tiny.webp"
            tiny_webp.write_bytes(_make_fake_webp_vp8l(10, 10))
            good_jpg = tdp / "good.jpg"
            good_jpg.write_bytes(_make_fake_jpeg(900, 600))
            good_webp = tdp / "good.webp"
            good_webp.write_bytes(_make_fake_webp_vp8x(1200, 900))

            rep_corrupt = ec.validate_listing_photos([str(trunc_jpg), str(zero_png)])
            self.assertFalse(rep_corrupt["ok"])
            self.assertEqual(len(rep_corrupt["errors"]), 2)

            rep_webp = ec.validate_listing_photos([str(tiny_webp), str(good_jpg), str(good_webp)])
            self.assertTrue(rep_webp["ok"])
            self.assertEqual(rep_webp["items"][0]["width"], 10)
            self.assertEqual(rep_webp["items"][0]["height"], 10)
            self.assertTrue(any("10x10px" in w for w in rep_webp["warnings"]))
            self.assertEqual((rep_webp["items"][1]["width"], rep_webp["items"][1]["height"]), (900, 600))
            self.assertEqual((rep_webp["items"][2]["width"], rep_webp["items"][2]["height"]), (1200, 900))

    def test_validate_preflight_linter_cli_and_dry_run_diff(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ebay_val_") as td:
            tdp = Path(td)
            img = tdp / "item.png"
            img.write_bytes(_make_fake_png(1000, 800))

            good_listing = {
                "title": "Vintage Brass Desk Lamp Tested Working",
                "description": "Clean mid-century desk lamp with original shade and fabric cord.",
                "price": 85.00,
                "condition": "USED_EXCELLENT",
                "category_id": "20706",
                "sku": "LAMP-001",
                "quantity": 1,
                "photos": [str(img)],
                "aspects": {"Material": ["Brass"]},
            }
            good_path = tdp / "good.json"
            good_path.write_text(json.dumps(good_listing), encoding="utf-8")

            # 1. Top-level --validate --file --json passes with exit 0
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ec.main(["--validate", "--file", str(good_path), "--cost-basis", "30", "--shipping-cost", "12", "--json"])
            out = json.loads(buf.getvalue())
            self.assertTrue(out["ok"])
            self.assertEqual(out["errors"], [])
            self.assertGreater(out["economics"]["net_profit"], 25.0)

            # 2. Invalid listing (title > 80 chars, script tag, bad condition, missing photo) exits 1
            bad_listing = {
                "title": "X" * 85,
                "description": "<script>alert(1)</script>",
                "price": 0.50,
                "condition": "MINTY_FRESH",
                "quantity": 0,
                "photos": [],
            }
            bad_path = tdp / "bad.json"
            bad_path.write_text(json.dumps(bad_listing), encoding="utf-8")
            buf_bad = io.StringIO()
            with self.assertRaises(SystemExit) as cm:
                with contextlib.redirect_stdout(buf_bad):
                    ec.main(["validate", "--file", str(bad_path), "--json"])
            self.assertEqual(cm.exception.code, 1)
            bad_out = json.loads(buf_bad.getvalue())
            self.assertFalse(bad_out["ok"])
            self.assertGreaterEqual(len(bad_out["errors"]), 5)

            # 3. post --dry-run --diff-against baseline --json reports exact changed fields
            revised = dict(good_listing, price=79.00, title="Vintage Brass Desk Lamp Tested Working (Reduced)")
            rev_path = tdp / "revised.json"
            rev_path.write_text(json.dumps(revised), encoding="utf-8")
            buf_dry = io.StringIO()
            with contextlib.redirect_stdout(buf_dry):
                ec.main(["post", "--file", str(rev_path), "--dry-run", "--diff-against", str(good_path), "--json"])
            dry_out = json.loads(buf_dry.getvalue())
            self.assertTrue(dry_out["ok"])
            self.assertTrue(dry_out["dry_run"])
            self.assertTrue(dry_out["diff"]["has_changes"])
            changed_paths = {c["path"] for c in dry_out["diff"]["changes"]}
            self.assertIn("price", changed_paths)
            self.assertIn("title", changed_paths)

            # 4. auto-drop dry-run --json computes price drop + net payout delta without modifying state file
            state_path = tdp / "drops.json"
            state_doc = {
                "drop_pct": 0.10,
                "round_to_whole_dollar": True,
                "items": [
                    {"ebay_id": "123456789012", "name": "Lamp", "current_price": 80.0, "min_floor_price": 50.0, "active": True},
                    {"ebay_id": "123456789013", "name": "FloorItem", "current_price": 20.0, "min_floor_price": 20.0, "active": True},
                ],
            }
            state_path.write_text(json.dumps(state_doc), encoding="utf-8")
            buf_drop = io.StringIO()
            with contextlib.redirect_stdout(buf_drop):
                ec.main(["auto-drop", "--state-file", str(state_path), "--json"])
            drop_out = json.loads(buf_drop.getvalue())
            self.assertTrue(drop_out["ok"])
            self.assertFalse(drop_out["applied"])
            self.assertEqual(drop_out["items"][0]["next_price"], 72.0)
            self.assertEqual(drop_out["items"][0]["delta"], -8.0)
            self.assertEqual(drop_out["items"][1]["action"], "skip_floor")

            # 5. Adversarial CLI boundaries: missing file, corrupt JSON, --fee-rate 0.0, --fee-rate 1.0, --price nan
            buf_missing = io.StringIO()
            with self.assertRaises(SystemExit) as cm_m:
                with contextlib.redirect_stdout(buf_missing):
                    ec.main(["--validate", "--file", str(tdp / "nope.json"), "--json"])
            self.assertEqual(cm_m.exception.code, 1)
            self.assertFalse(json.loads(buf_missing.getvalue())["ok"])

            corrupt_path = tdp / "corrupt.json"
            corrupt_path.write_text("{not valid json", encoding="utf-8")
            buf_corrupt = io.StringIO()
            with self.assertRaises(SystemExit) as cm_c:
                with contextlib.redirect_stdout(buf_corrupt):
                    ec.main(["validate", "--file", str(corrupt_path), "--json"])
            self.assertEqual(cm_c.exception.code, 1)
            self.assertFalse(json.loads(buf_corrupt.getvalue())["ok"])

            # --fee-rate 0.0 must be respected (not coerced to default 0.1325)
            buf_zero_fee = io.StringIO()
            with contextlib.redirect_stdout(buf_zero_fee):
                ec.main(["--validate", "--file", str(good_path), "--fee-rate", "0.0", "--json"])
            zero_fee_out = json.loads(buf_zero_fee.getvalue())
            self.assertEqual(zero_fee_out["economics"]["fee_rate"], 0.0)
            self.assertEqual(zero_fee_out["economics"]["final_value_fee"], 0.40)

            # --fee-rate 1.0 produces breakeven_price=None without TypeError formatting crash
            buf_max_fee = io.StringIO()
            with contextlib.redirect_stdout(buf_max_fee):
                ec.main(["--validate", "--file", str(good_path), "--fee-rate", "1.0", "--cost-basis", "50", "--json"])
            max_fee_out = json.loads(buf_max_fee.getvalue())
            self.assertTrue(max_fee_out["ok"])
            self.assertIsNone(max_fee_out["economics"]["breakeven_price"])

            # post --dry-run --price nan exits cleanly with JSON error
            buf_nan = io.StringIO()
            with self.assertRaises(SystemExit) as cm_nan:
                with contextlib.redirect_stdout(buf_nan):
                    ec.main(["post", "--file", str(good_path), "--price", "nan", "--dry-run", "--json"])
            self.assertEqual(cm_nan.exception.code, 1)
            self.assertFalse(json.loads(buf_nan.getvalue())["ok"])

            # auto-drop with invalid drop_pct exits cleanly with JSON error
            bad_state = tdp / "bad_drops.json"
            bad_state.write_text(json.dumps({"drop_pct": 1.5, "items": []}), encoding="utf-8")
            buf_bad_drop = io.StringIO()
            with self.assertRaises(SystemExit) as cm_bd:
                with contextlib.redirect_stdout(buf_bad_drop):
                    ec.main(["auto-drop", "--state-file", str(bad_state), "--json"])
            self.assertEqual(cm_bd.exception.code, 1)
            self.assertFalse(json.loads(buf_bad_drop.getvalue())["ok"])

            # Cycle 2 CLI regressions:
            # a) Top-level --file before `validate` subcommand must not be clobbered to None
            buf_top_file = io.StringIO()
            with contextlib.redirect_stdout(buf_top_file):
                ec.main(["--file", str(good_path), "validate", "--json"])
            self.assertTrue(json.loads(buf_top_file.getvalue())["ok"])

            # b) cmd_post rejects non-list photos and non-dict aspects cleanly under --dry-run --json
            bad_photos_path = tdp / "bad_photos.json"
            bad_photos_path.write_text(json.dumps(dict(good_listing, photos="https://example.com/a.jpg")), encoding="utf-8")
            buf_bp = io.StringIO()
            with self.assertRaises(SystemExit) as cm_bp:
                with contextlib.redirect_stdout(buf_bp):
                    ec.main(["post", "--file", str(bad_photos_path), "--dry-run", "--json"])
            self.assertEqual(cm_bp.exception.code, 1)
            self.assertFalse(json.loads(buf_bp.getvalue())["ok"])

            bad_aspects_path = tdp / "bad_aspects.json"
            bad_aspects_path.write_text(json.dumps(dict(good_listing, aspects=["not", "a", "dict"])), encoding="utf-8")
            buf_ba = io.StringIO()
            with self.assertRaises(SystemExit) as cm_ba:
                with contextlib.redirect_stdout(buf_ba):
                    ec.main(["post", "--file", str(bad_aspects_path), "--dry-run", "--json"])
            self.assertEqual(cm_ba.exception.code, 1)
            self.assertFalse(json.loads(buf_ba.getvalue())["ok"])

            # c) auto-drop rejects bool prices and non-list items cleanly
            bool_state = tdp / "bool_drops.json"
            bool_state.write_text(
                json.dumps({"drop_pct": 0.1, "items": [{"ebay_id": "123456789012", "current_price": True}]}),
                encoding="utf-8",
            )
            buf_bool = io.StringIO()
            with self.assertRaises(SystemExit) as cm_bool:
                with contextlib.redirect_stdout(buf_bool):
                    ec.main(["auto-drop", "--state-file", str(bool_state), "--json"])
            self.assertEqual(cm_bool.exception.code, 1)
            self.assertFalse(json.loads(buf_bool.getvalue())["ok"])

            nonlist_state = tdp / "nonlist_drops.json"
            nonlist_state.write_text(json.dumps({"drop_pct": 0.1, "items": "oops"}), encoding="utf-8")
            buf_nl = io.StringIO()
            with self.assertRaises(SystemExit) as cm_nl:
                with contextlib.redirect_stdout(buf_nl):
                    ec.main(["auto-drop", "--state-file", str(nonlist_state), "--json"])
            self.assertEqual(cm_nl.exception.code, 1)
            self.assertFalse(json.loads(buf_nl.getvalue())["ok"])

            # d) auto-drop --apply persists item #1 even when item #2 fails mid-run (prevents double-drops)
            partial_state = tdp / "partial_drops.json"
            partial_state.write_text(
                json.dumps({
                    "drop_pct": 0.10,
                    "items": [
                        {"ebay_id": "123456789012", "name": "First", "current_price": 100.0, "min_floor_price": 50.0, "active": True},
                        {"ebay_id": "123456789013", "name": "Second", "current_price": 80.0, "min_floor_price": 50.0, "active": True},
                    ],
                }),
                encoding="utf-8",
            )
            call_idx = {"n": 0}

            def fake_revise(_tok, iid, new_px, sandbox=False):
                call_idx["n"] += 1
                if call_idx["n"] == 1:
                    return "inventory_api"
                raise ec.EbayAPIError(500, "PUT", "http://mock/offer", {"error": "boom"})

            with mock.patch.object(ec, "refresh_access_token", return_value="tok_test"), \
                 mock.patch.object(ec, "revise_listing_price", side_effect=fake_revise):
                with self.assertRaises(ec.EbayAPIError):
                    ec.main(["auto-drop", "--state-file", str(partial_state), "--apply", "--json"])
            saved_after = json.loads(partial_state.read_text(encoding="utf-8"))
            self.assertEqual(saved_after["items"][0]["current_price"], 90.0)
            self.assertEqual(saved_after["items"][1]["current_price"], 80.0)

            # e) resell --price nan must fail cleanly instead of silently pricing at $1.00
            resell_dir = tdp / "archived_item"
            (resell_dir / "images").mkdir(parents=True)
            (resell_dir / "images" / "01.png").write_bytes(_make_fake_png(800, 600))
            (resell_dir / "metadata.json").write_text(
                json.dumps({"item_id": "123456789012", "title": "Vintage Camera", "purchase_price": 450.0}),
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as cm_resell:
                ec.main(["resell", str(resell_dir), "--price", "nan", "--dry-run"])
            self.assertNotEqual(cm_resell.exception.code, 0)

    def test_trading_api_retry_on_503(self) -> None:
        attempts = {"n": 0}

        class MockTradingHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                pass

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0") or "0")
                _ = self.rfile.read(n)
                attempts["n"] += 1
                if attempts["n"] == 1:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"Service Unavailable")
                    return
                xml_resp = (
                    b'<?xml version="1.0" encoding="utf-8"?>'
                    b'<GetUserResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
                    b"<Ack>Success</Ack><User><UserID>test_seller</UserID></User></GetUserResponse>"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(xml_resp)))
                self.end_headers()
                self.wfile.write(xml_resp)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockTradingHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            fake_ep = {"auth_web": base, "api": base, "apim": base, "itm_web": base}
            with mock.patch.object(ec, "endpoints", return_value=fake_ep), \
                 mock.patch.object(ec.time, "sleep", return_value=None):
                root = ec.trading_api_call("GetUser", "<GetUserRequest/>", "tok_test", sandbox=False, retries=2, backoff_base=0.01)
            ns = {"e": "urn:ebay:apis:eBLBaseComponents"}
            self.assertEqual(root.findtext("e:Ack", "", ns), "Success")
            self.assertEqual(attempts["n"], 2)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()

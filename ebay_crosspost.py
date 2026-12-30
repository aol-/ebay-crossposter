#!/usr/bin/env python3
"""
eBay Cross-Poster CLI (Official eBay Sell Inventory + Media + Taxonomy REST APIs)
=================================================================================
Zero-dependency Python 3 tool for cross-posting listings (e.g., from Facebook
Marketplace) directly to your eBay seller account via official OAuth2 REST APIs:

  1. `auth-url`         -> Print your eBay OAuth2 consent link
  2. `exchange-code`    -> Exchange OAuth code for access + refresh tokens
  3. `init-policies`    -> Discover your Fulfillment / Payment / Return Policy IDs
                           and Inventory Location (or create a default location)
  4. `suggest-category` -> Query eBay Commerce Taxonomy API for exact categoryId
  5. `post`             -> Upload local photos via Media API (createImageFromFile),
                           create Inventory Item, create Offer, and publish live
                           (supports --dry-run and --draft-only)

License: GPL-3.0-or-later
"""

import os
import re
import sys
import csv
import json
import math
import time
import uuid
import html as html_mod
import email
import email.utils
import base64
import struct
import hashlib
import argparse
import mimetypes
import concurrent.futures
import urllib.parse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "1.3.0"
DEFAULT_EBAY_FEE_RATE = 0.1325
MAX_EBAY_PHOTOS = 24
MAX_EBAY_PHOTO_BYTES = 12 * 1024 * 1024
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}


class EbayAPIError(RuntimeError):
    """Structured HTTP error raised by eBay REST/Trading helpers."""

    def __init__(self, status: int, method: str, url: str, payload: dict) -> None:
        self.status = int(status)
        self.method = method
        self.url = url
        self.payload = payload
        super().__init__(f"HTTP {self.status} {method} {url}: {json.dumps(payload, indent=2)}")

OAUTH_SCOPES = [
    "https://api.ebay.com/oauth/api_scope",
    "https://api.ebay.com/oauth/api_scope/sell.inventory",
    "https://api.ebay.com/oauth/api_scope/sell.account",
    "https://api.ebay.com/oauth/api_scope/sell.account.readonly",
]

VALID_CONDITIONS = {
    "NEW",
    "LIKE_NEW",
    "NEW_OTHER",
    "NEW_WITH_DEFECTS",
    "CERTIFIED_REFURBISHED",
    "EXCELLENT_REFURBISHED",
    "VERY_GOOD_REFURBISHED",
    "GOOD_REFURBISHED",
    "SELLER_REFURBISHED",
    "USED_EXCELLENT",
    "USED_VERY_GOOD",
    "USED_GOOD",
    "USED_ACCEPTABLE",
    "FOR_PARTS_OR_NOT_WORKING",
}

CONDITION_ID_TO_ENUM = {
    "1000": "NEW",
    "1500": "NEW_OTHER",
    "1750": "NEW_WITH_DEFECTS",
    "2000": "CERTIFIED_REFURBISHED",
    "2010": "EXCELLENT_REFURBISHED",
    "2020": "VERY_GOOD_REFURBISHED",
    "2030": "GOOD_REFURBISHED",
    "2500": "SELLER_REFURBISHED",
    "2750": "LIKE_NEW",
    "3000": "USED_EXCELLENT",
    "4000": "USED_VERY_GOOD",
    "5000": "USED_GOOD",
    "6000": "USED_ACCEPTABLE",
    "7000": "FOR_PARTS_OR_NOT_WORKING",
}


def load_dotenv(env_path: Path) -> None:
    """Minimal .env loader (no external dependencies)."""
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def endpoints(sandbox: bool) -> dict:
    if sandbox:
        return {
            "auth_web": "https://auth.sandbox.ebay.com/oauth2/authorize",
            "api": "https://api.sandbox.ebay.com",
            "apim": "https://apim.sandbox.ebay.com",
            "itm_web": "https://www.sandbox.ebay.com/itm",
        }
    return {
        "auth_web": "https://auth.ebay.com/oauth2/authorize",
        "api": "https://api.ebay.com",
        "apim": "https://apim.ebay.com",
        "itm_web": "https://www.ebay.com/itm",
    }


def _basic_auth_header(client_id: str, client_secret: str) -> str:
    raw = f"{client_id}:{client_secret}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _retry_delay_seconds(attempt: int, backoff_base: float, backoff_max: float, retry_after_hdr: str | None = None) -> float:
    if retry_after_hdr:
        try:
            ra = float(str(retry_after_hdr).strip())
            if math.isfinite(ra) and ra >= 0:
                return min(ra, backoff_max)
        except (TypeError, ValueError):
            pass
    if backoff_base <= 0:
        return 0.0
    return min(backoff_max, backoff_base * (2**attempt))


def http_json(
    method: str,
    url: str,
    headers: dict,
    body: dict | bytes | None = None,
    timeout: int = 30,
    retries: int = 3,
    backoff_base: float = 0.5,
    backoff_max: float = 8.0,
) -> tuple[int, dict, dict]:
    data = None
    req_headers = dict(headers)
    if isinstance(body, dict):
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif isinstance(body, (bytes, bytearray)):
        data = bytes(body)

    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError as exc:
                    raise EbayAPIError(resp.status, method, url, {"error": "invalid_json", "raw": raw[:300]}) from exc
                return resp.status, dict(resp.headers.items()), parsed
        except urllib.error.HTTPError as e:
            code = int(e.code)
            retry_after = e.headers.get("Retry-After") if e.headers else None
            raw = e.read().decode("utf-8", errors="replace")
            e.close()
            try:
                err_json = json.loads(raw) if raw.strip() else {"raw": raw}
            except Exception:
                err_json = {"raw": raw}
            if code in RETRYABLE_HTTP_CODES and attempt + 1 < attempts:
                delay = _retry_delay_seconds(attempt, backoff_base, backoff_max, retry_after)
                if delay > 0:
                    time.sleep(delay)
                continue
            raise EbayAPIError(code, method, url, err_json) from e
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt + 1 < attempts:
                delay = _retry_delay_seconds(attempt, backoff_base, backoff_max)
                if delay > 0:
                    time.sleep(delay)
                continue
            raise
    raise RuntimeError(f"Unreachable retry exhaustion for {method} {url}")


def calculate_ebay_fees_and_margin(
    price: float,
    *,
    fee_rate: float = DEFAULT_EBAY_FEE_RATE,
    fixed_fee: float | None = None,
    ad_rate_pct: float = 0.0,
    shipping_cost: float = 0.0,
    buyer_shipping: float = 0.0,
    sales_tax_pct: float = 0.0,
    cost_basis: float | None = None,
) -> dict:
    """Compute estimated eBay Final Value Fee, promoted ad fee, net payout, profit, margin, and breakeven price."""
    for name, val in (
        ("price", price),
        ("fee_rate", fee_rate),
        ("ad_rate_pct", ad_rate_pct),
        ("shipping_cost", shipping_cost),
        ("buyer_shipping", buyer_shipping),
        ("sales_tax_pct", sales_tax_pct),
    ):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"{name} must be a finite number")
        if float(val) < 0:
            raise ValueError(f"{name} cannot be negative")

    if float(fee_rate) > 1.0:
        raise ValueError("fee_rate must be between 0.0 and 1.0")
    if float(ad_rate_pct) > 100.0:
        raise ValueError("ad_rate_pct must be between 0 and 100")
    if float(sales_tax_pct) > 100.0:
        raise ValueError("sales_tax_pct must be between 0 and 100")

    if cost_basis is not None:
        if isinstance(cost_basis, bool) or not isinstance(cost_basis, (int, float)) or not math.isfinite(float(cost_basis)) or float(cost_basis) < 0:
            raise ValueError("cost_basis must be a non-negative finite number")

    p = float(price)
    bship = float(buyer_shipping)
    scost = float(shipping_cost)
    frate = float(fee_rate)
    arate = float(ad_rate_pct) / 100.0
    tax_mult = 1.0 + (float(sales_tax_pct) / 100.0)
    gross = round(p + bship, 2)
    if fixed_fee is not None and (isinstance(fixed_fee, bool) or not isinstance(fixed_fee, (int, float))):
        raise ValueError("fixed_fee must be a non-negative finite number")
    per_order_fee = float(fixed_fee) if fixed_fee is not None else (0.30 if gross <= 10.0 else 0.40)
    if not math.isfinite(per_order_fee) or per_order_fee < 0:
        raise ValueError("fixed_fee must be a non-negative finite number")

    fvf_base = (p + bship) * tax_mult
    final_value_fee = round(fvf_base * frate + per_order_fee, 2)
    promoted_ad_fee = round(fvf_base * arate, 2)
    total_fees = round(final_value_fee + promoted_ad_fee, 2)
    net_payout = round(gross - total_fees - scost, 2)

    net_profit = round(net_payout - float(cost_basis), 2) if cost_basis is not None else None
    margin_num = net_profit if net_profit is not None else net_payout
    net_margin_pct = round((margin_num / gross) * 100.0, 2) if gross > 0 else 0.0
    roi_pct = round((net_profit / float(cost_basis)) * 100.0, 2) if (net_profit is not None and float(cost_basis) > 0) else None

    effective_rate = (frate + arate) * tax_mult
    target_cost = scost + per_order_fee + (float(cost_basis) if cost_basis is not None else 0.0)
    if effective_rate < 0.99:
        breakeven_gross = target_cost / (1.0 - effective_rate)
        breakeven_price = round(max(0.0, breakeven_gross - bship), 2)
    else:
        breakeven_price = None

    return {
        "gross_sale": gross,
        "item_price": round(p, 2),
        "buyer_shipping": round(bship, 2),
        "fee_rate": frate,
        "fixed_fee": round(per_order_fee, 2),
        "final_value_fee": final_value_fee,
        "promoted_ad_fee": promoted_ad_fee,
        "total_fees": total_fees,
        "shipping_cost": round(scost, 2),
        "net_payout": net_payout,
        "cost_basis": round(float(cost_basis), 2) if cost_basis is not None else None,
        "net_profit": net_profit,
        "net_margin_pct": net_margin_pct,
        "roi_pct": roi_pct,
        "breakeven_price": breakeven_price,
    }


def validate_listing_photos(
    photos: list,
    *,
    base_dir: Path | None = None,
    min_long_edge: int = 500,
    max_bytes: int = MAX_EBAY_PHOTO_BYTES,
) -> dict:
    """Pre-flight validate listing photo paths/URLs (count, existence, magic bytes, dimensions, duplicates)."""
    errors: list[str] = []
    warnings: list[str] = []
    checked: list[dict] = []

    if not isinstance(photos, list):
        return {"ok": False, "count": 0, "errors": ["'photos' must be a list"], "warnings": [], "items": []}
    if len(photos) == 0:
        errors.append("eBay requires at least 1 photo in 'photos'")
    elif len(photos) > MAX_EBAY_PHOTOS:
        errors.append(f"Too many photos ({len(photos)}); eBay allows at most {MAX_EBAY_PHOTOS}")

    seen_urls: set[str] = set()
    seen_hashes: set[str] = set()

    for idx, raw in enumerate(photos):
        entry = str(raw or "").strip()
        if not entry:
            errors.append(f"Photo #{idx + 1}: empty path/URL")
            continue
        parsed = urllib.parse.urlparse(entry)
        if parsed.scheme in ("http", "https"):
            if parsed.scheme == "http":
                warnings.append(f"Photo #{idx + 1}: plain http:// URL may be rejected by eBay ({entry}); prefer https://")
            if not parsed.netloc:
                errors.append(f"Photo #{idx + 1}: invalid remote URL {entry!r}")
                continue
            if entry in seen_urls:
                warnings.append(f"Photo #{idx + 1}: duplicate URL ({entry})")
            seen_urls.add(entry)
            checked.append({"index": idx + 1, "kind": "remote_url", "source": entry, "ok": True})
            continue
        if parsed.scheme and len(parsed.scheme) > 1:
            errors.append(f"Photo #{idx + 1}: unsupported URL scheme {parsed.scheme!r}")
            continue

        p = Path(entry).expanduser()
        if not p.is_absolute() and base_dir is not None:
            p = (base_dir / p).resolve()
        if not p.is_file():
            errors.append(f"Photo #{idx + 1}: local file not found ({entry})")
            checked.append({"index": idx + 1, "kind": "local_file", "source": str(p), "ok": False})
            continue

        try:
            size = p.stat().st_size
            if size == 0:
                errors.append(f"Photo #{idx + 1}: empty image file ({p.name})")
                checked.append({"index": idx + 1, "kind": "local_file", "source": str(p), "ok": False})
                continue
            if size > max_bytes:
                errors.append(f"Photo #{idx + 1}: exceeds {max_bytes // (1024 * 1024)} MiB eBay limit ({p.name}, {size} bytes)")
                checked.append({"index": idx + 1, "kind": "local_file", "source": str(p), "ok": False})
                continue
            raw_bytes = p.read_bytes()
        except OSError as exc:
            errors.append(f"Photo #{idx + 1}: cannot read file ({p.name}: {exc})")
            checked.append({"index": idx + 1, "kind": "local_file", "source": str(p), "ok": False})
            continue
        fmt, w, h = _detect_image_dims(raw_bytes)
        if not fmt or w <= 0 or h <= 0:
            errors.append(f"Photo #{idx + 1}: unrecognized, zero-dimension, or corrupt image format ({p.name})")
            checked.append({"index": idx + 1, "kind": "local_file", "source": str(p), "ok": False})
            continue
        if max(w, h) < min_long_edge:
            warnings.append(
                f"Photo #{idx + 1}: {p.name} is {w}x{h}px (eBay recommends longest side >= {min_long_edge}px)"
            )
        sha = hashlib.sha256(raw_bytes).hexdigest()
        if sha in seen_hashes:
            warnings.append(f"Photo #{idx + 1}: duplicate image content ({p.name})")
        seen_hashes.add(sha)
        checked.append({
            "index": idx + 1,
            "kind": "local_file",
            "source": str(p),
            "format": fmt,
            "width": w,
            "height": h,
            "bytes": size,
            "sha256": sha[:12],
            "ok": True,
        })

    return {
        "ok": len(errors) == 0,
        "count": len(photos),
        "errors": errors,
        "warnings": warnings,
        "items": checked,
    }


def lint_listing(
    item: dict,
    *,
    base_dir: Path | None = None,
    cost_basis: float | None = None,
    shipping_cost: float = 0.0,
    fee_rate: float = DEFAULT_EBAY_FEE_RATE,
    ad_rate_pct: float = 0.0,
) -> dict:
    """Comprehensive offline pre-flight linter for an eBay listing dict."""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(item, dict):
        return {"ok": False, "errors": ["Listing root must be a JSON object"], "warnings": [], "photo_report": {}, "economics": None}

    title = str(item.get("title") or "").strip()
    if not title:
        errors.append("Missing required field: 'title'")
    else:
        if len(title) > 80:
            errors.append(f"Title exceeds eBay 80-character limit ({len(title)} chars)")
        if title.isupper() and len(title) >= 12:
            warnings.append("Title is ALL CAPS (eBay search prefers mixed case)")

    desc = str(item.get("description") or "").strip()
    if not desc:
        errors.append("Missing required field: 'description'")
    else:
        if len(desc) > 500000:
            errors.append(f"Description exceeds 500,000-character limit ({len(desc)} chars)")
        if re.search(r"(?i)<script\b|javascript:|on(?:load|error|click)\s*=", desc):
            errors.append("Description contains active script content disallowed by eBay")

    raw_price = item.get("price")
    price_val: float | None = None
    if raw_price is None or isinstance(raw_price, bool):
        errors.append("Missing or invalid numeric field: 'price'")
    else:
        try:
            pv = float(raw_price)
            if not math.isfinite(pv) or pv < 0.99:
                errors.append(f"Price must be a finite number >= $0.99 (got {raw_price!r})")
            else:
                price_val = round(pv, 2)
        except (TypeError, ValueError):
            errors.append(f"Price must be numeric (got {raw_price!r})")

    qty = item.get("quantity", 1)
    if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
        errors.append(f"Quantity must be a positive integer >= 1 (got {qty!r})")

    cond = str(item.get("condition") or "").strip().upper()
    if not cond or cond not in VALID_CONDITIONS:
        errors.append(f"Invalid condition {cond!r} (expected one of {len(VALID_CONDITIONS)} valid eBay enums)")

    sku = str(item.get("sku") or "").strip()
    if sku and len(sku) > 50:
        errors.append(f"SKU exceeds eBay 50-character limit ({len(sku)} chars)")
    if sku and not re.fullmatch(r"[A-Za-z0-9._-]+", sku):
        warnings.append(f"SKU {sku!r} contains special characters; alphanumeric/hyphen/underscore is safest")

    cat_id = str(item.get("category_id") or "").strip()
    if cat_id and not cat_id.isdigit():
        errors.append(f"category_id must be numeric (got {cat_id!r})")
    elif not cat_id:
        warnings.append("category_id is empty (will rely on Taxonomy auto-suggestion at post time)")

    aspects = item.get("aspects")
    if aspects is not None:
        if not isinstance(aspects, dict):
            errors.append("'aspects' must be an object mapping aspect names to string/list values")
        else:
            for ak, av in aspects.items():
                vals = av if isinstance(av, list) else [av]
                for v in vals:
                    if len(str(v)) > 65:
                        warnings.append(f"Aspect '{ak}' value exceeds eBay 65-character limit ({len(str(v))} chars)")

    photo_report = validate_listing_photos(item.get("photos", []), base_dir=base_dir)
    errors.extend(photo_report["errors"])
    warnings.extend(photo_report["warnings"])

    economics = None
    if price_val is not None:
        raw_cost = cost_basis if cost_basis is not None else item.get("cost_basis")
        raw_ship = shipping_cost if shipping_cost != 0.0 else item.get("shipping_cost", 0.0)
        raw_bship = item.get("buyer_shipping", 0.0)
        try:
            for field_lbl, raw_val in (("cost_basis", raw_cost), ("shipping_cost", raw_ship), ("buyer_shipping", raw_bship)):
                if isinstance(raw_val, bool):
                    raise ValueError(f"{field_lbl} must be numeric, not boolean")
            eff_cost = float(raw_cost) if raw_cost is not None else None
            eff_ship = float(raw_ship or 0.0)
            eff_bship = float(raw_bship or 0.0)
            economics = calculate_ebay_fees_and_margin(
                price_val,
                fee_rate=fee_rate,
                ad_rate_pct=ad_rate_pct,
                shipping_cost=eff_ship,
                buyer_shipping=eff_bship,
                cost_basis=eff_cost,
            )
            if economics["net_payout"] <= 0:
                warnings.append(f"Estimated net payout is non-positive (${economics['net_payout']:.2f}) after fees/shipping")
            elif economics["net_profit"] is not None and economics["net_profit"] < 0:
                be_str = f"${economics['breakeven_price']:.2f}" if economics["breakeven_price"] is not None else "N/A"
                warnings.append(
                    f"Negative estimated net profit (${economics['net_profit']:.2f}; breakeven is {be_str})"
                )
        except (TypeError, ValueError) as exc:
            errors.append(f"Economics calculation failed: {exc}")

    return {
        "ok": len(errors) == 0,
        "version": VERSION,
        "title": title,
        "sku": sku,
        "errors": errors,
        "warnings": warnings,
        "photo_report": photo_report,
        "economics": economics,
    }


def diff_listing_payloads(before: dict, after: dict) -> dict:
    """Compute a deterministic field-level dry-run diff between two listing/offer payload dicts."""
    changes: list[dict] = []

    def _walk(a, b, prefix: str) -> None:
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(set(a.keys()) | set(b.keys())):
                path = f"{prefix}.{key}" if prefix else str(key)
                if key not in a:
                    changes.append({"path": path, "change": "added", "before": None, "after": b[key]})
                elif key not in b:
                    changes.append({"path": path, "change": "removed", "before": a[key], "after": None})
                else:
                    _walk(a[key], b[key], path)
            return
        if a != b:
            changes.append({"path": prefix or "$", "change": "changed", "before": a, "after": b})

    _walk(before if isinstance(before, dict) else {}, after if isinstance(after, dict) else {}, "")
    return {
        "has_changes": len(changes) > 0,
        "changed_count": len(changes),
        "changes": changes,
    }


def refresh_access_token(sandbox: bool) -> str:
    """Returns a valid User OAuth access token (refreshing from EBAY_REFRESH_TOKEN if available)."""
    direct = os.getenv("EBAY_ACCESS_TOKEN", "").strip()
    refresh = os.getenv("EBAY_REFRESH_TOKEN", "").strip()
    client_id = os.getenv("EBAY_CLIENT_ID", "").strip()
    client_secret = os.getenv("EBAY_CLIENT_SECRET", "").strip()

    if refresh and client_id and client_secret:
        ep = endpoints(sandbox)
        form = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "scope": " ".join(OAUTH_SCOPES),
        }).encode("utf-8")
        _, _, data = http_json(
            "POST",
            f"{ep['api']}/identity/v1/oauth2/token",
            headers={
                "Authorization": _basic_auth_header(client_id, client_secret),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            body=form,
        )
        token = data.get("access_token", "").strip()
        if not token:
            raise RuntimeError(f"Failed to refresh eBay access token: {data}")
        return token

    if direct:
        return direct

    raise RuntimeError(
        "Missing eBay credentials. Set EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, and EBAY_REFRESH_TOKEN "
        "(or EBAY_ACCESS_TOKEN) in your .env file. Run `ebay_crosspost.py auth-url` to begin."
    )


def upload_local_image(token: str, image_path: Path, sandbox: bool) -> str:
    """Uploads a local photo to eBay Picture Services via Commerce Media API (createImageFromFile)."""
    if not image_path.exists():
        raise FileNotFoundError(f"Photo not found: {image_path}")
    ep = endpoints(sandbox)
    boundary = f"----ebayCrosspost{uuid.uuid4().hex}"
    mime = mimetypes.guess_type(str(image_path))[0] or "image/jpeg"
    file_bytes = image_path.read_bytes()

    parts = [
        f"--{boundary}\r\n".encode("ascii"),
        f'Content-Disposition: form-data; name="image"; filename="{image_path.name}"\r\n'.encode("utf-8"),
        f"Content-Type: {mime}\r\n\r\n".encode("ascii"),
        file_bytes,
        f"\r\n--{boundary}--\r\n".encode("ascii"),
    ]
    payload = b"".join(parts)

    _, resp_headers, resp_json = http_json(
        "POST",
        f"{ep['apim']}/commerce/media/v1_beta/image/create_image_from_file",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        body=payload,
        timeout=60,
    )
    image_url = resp_json.get("imageUrl")
    if not image_url:
        # Fallback: inspect Location header if EPS returned resource URI
        loc = resp_headers.get("Location") or resp_headers.get("location")
        if loc:
            _, _, img_meta = http_json("GET", loc, headers={"Authorization": f"Bearer {token}"})
            image_url = img_meta.get("imageUrl")
    if not image_url:
        raise RuntimeError(f"Image upload succeeded but no imageUrl returned: {resp_json}")
    return image_url


def cmd_auth_url(args) -> None:
    client_id = args.client_id or os.getenv("EBAY_CLIENT_ID", "").strip()
    ru_name = args.ru_name or os.getenv("EBAY_RU_NAME", "").strip()
    if not client_id or not ru_name:
        sys.exit("Error: Provide --client-id and --ru-name (or set EBAY_CLIENT_ID and EBAY_RU_NAME in .env).")
    ep = endpoints(args.sandbox)
    params = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": ru_name,
        "response_type": "code",
        "scope": " ".join(OAUTH_SCOPES),
    })
    print("\nOpen this URL in your browser, sign in to eBay, approve access, and copy the `code=` query parameter:\n")
    print(f"{ep['auth_web']}?{params}\n")


def cmd_exchange_code(args) -> None:
    client_id = args.client_id or os.getenv("EBAY_CLIENT_ID", "").strip()
    client_secret = args.client_secret or os.getenv("EBAY_CLIENT_SECRET", "").strip()
    ru_name = args.ru_name or os.getenv("EBAY_RU_NAME", "").strip()
    if not (client_id and client_secret and ru_name):
        sys.exit("Error: Set EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, and EBAY_RU_NAME in .env or via CLI flags.")

    code = urllib.parse.unquote(args.code.strip())
    ep = endpoints(args.sandbox)
    form = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": ru_name,
    }).encode("utf-8")

    _, _, data = http_json(
        "POST",
        f"{ep['api']}/identity/v1/oauth2/token",
        headers={
            "Authorization": _basic_auth_header(client_id, client_secret),
            "Content-Type": "application/x-www-form-urlencoded",
        },
        body=form,
    )
    print("\nOAuth token exchange succeeded! Add this to your .env:\n")
    print(f"EBAY_REFRESH_TOKEN={data.get('refresh_token', '')}")
    print(f"# Access token expires in {data.get('expires_in', 7200)}s; refresh token expires in {data.get('refresh_token_expires_in', '18 months')}s\n")


def cmd_init_policies(args) -> None:
    token = refresh_access_token(args.sandbox)
    ep = endpoints(args.sandbox)
    mkt = args.marketplace
    auth_h = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    if args.create_location:
        loc_key = args.create_location
        if not (args.postal_code and args.city and args.state):
            sys.exit("Error: --create-location requires --city, --state, and --postal-code.")
        loc_body = {
            "location": {
                "address": {
                    "city": args.city,
                    "stateOrProvince": args.state,
                    "postalCode": args.postal_code,
                    "country": args.country,
                }
            },
            "name": f"Default Location ({args.city})",
            "merchantLocationStatus": "ENABLED",
            "locationTypes": ["WAREHOUSE"],
        }
        http_json(
            "POST",
            f"{ep['api']}/sell/inventory/v1/location/{urllib.parse.quote(loc_key)}",
            headers={**auth_h, "Content-Language": "en-US"},
            body=loc_body,
        )
        print(f"Created inventory location: {loc_key}")

    print(f"\n=== eBay Business Policies ({mkt}) ===")
    for label, path, list_key, id_key in [
        ("Fulfillment Policies", f"/sell/account/v1/fulfillment_policy?marketplace_id={mkt}", "fulfillmentPolicies", "fulfillmentPolicyId"),
        ("Payment Policies", f"/sell/account/v1/payment_policy?marketplace_id={mkt}", "paymentPolicies", "paymentPolicyId"),
        ("Return Policies", f"/sell/account/v1/return_policy?marketplace_id={mkt}", "returnPolicies", "returnPolicyId"),
        ("Inventory Locations", "/sell/inventory/v1/location?limit=20", "locations", "merchantLocationKey"),
    ]:
        _, _, res = http_json("GET", f"{ep['api']}{path}", headers=auth_h)
        items = res.get(list_key, [])
        print(f"\n{label} ({len(items)}):")
        for it in items:
            print(f"  - {it.get(id_key)} | {it.get('name', '(unnamed)')}")


def cmd_suggest_category(args) -> None:
    token = refresh_access_token(args.sandbox)
    ep = endpoints(args.sandbox)
    q = urllib.parse.quote(args.query)
    _, _, res = http_json(
        "GET",
        f"{ep['api']}/commerce/taxonomy/v1/category_tree/{args.tree_id}/get_category_suggestions?q={q}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    suggestions = res.get("categorySuggestions", [])
    print(f"\nTop eBay Category Suggestions for '{args.query}':\n")
    for s in suggestions[:8]:
        cat = s.get("category", {})
        ancestors = " > ".join(a.get("categoryName", "") for a in reversed(s.get("categoryTreeNodeAncestors", [])))
        path_str = f"{ancestors} > {cat.get('categoryName')}" if ancestors else cat.get("categoryName")
        print(f"  [{cat.get('categoryId')}] {path_str}")


def _emit_cli_error(message: str, json_out: bool = False, code: int = 1) -> None:
    if json_out:
        print(json.dumps({"ok": False, "error": message}, indent=2))
    else:
        print(f"Error: {message}", file=sys.stderr)
    raise SystemExit(code)


def _arg_float(args, name: str, default: float | None) -> float | None:
    val = getattr(args, name, None)
    return default if val is None else val


def build_listing_data(args) -> dict:
    data = {}
    if getattr(args, "file", None):
        file_path = Path(args.file)
        if not file_path.is_file():
            raise ValueError(f"Listing file not found: {file_path}")
        try:
            loaded = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid JSON in listing file {file_path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"Listing file {file_path} must contain a JSON object")
        data = loaded

    # CLI flags override JSON fields if provided
    if args.title:
        data["title"] = args.title
    if args.description:
        data["description"] = args.description
    if args.price is not None:
        data["price"] = float(args.price)
    if args.condition:
        data["condition"] = args.condition.upper()
    if args.category_id:
        data["category_id"] = str(args.category_id)
    if args.sku:
        data["sku"] = args.sku
    if args.quantity is not None:
        data["quantity"] = int(args.quantity)
    if args.photos:
        data["photos"] = list(args.photos)

    data.setdefault("condition", "USED_EXCELLENT")
    data.setdefault("quantity", 1)
    data.setdefault("currency", "USD")
    data.setdefault("marketplace", os.getenv("EBAY_MARKETPLACE", "EBAY_US"))
    data.setdefault("sku", f"FBMP-{uuid.uuid4().hex[:8].upper()}")
    data.setdefault("aspects", {})
    data.setdefault("photos", [])
    return data


def cmd_validate(args) -> None:
    json_out = bool(getattr(args, "json_out", False))
    try:
        item = build_listing_data(args)
    except ValueError as exc:
        _emit_cli_error(str(exc), json_out=json_out, code=1)
    base_dir = Path(args.file).resolve().parent if getattr(args, "file", None) else Path.cwd()
    report = lint_listing(
        item,
        base_dir=base_dir,
        cost_basis=_arg_float(args, "cost_basis", None),
        shipping_cost=_arg_float(args, "shipping_cost", 0.0),
        fee_rate=_arg_float(args, "fee_rate", DEFAULT_EBAY_FEE_RATE),
        ad_rate_pct=_arg_float(args, "ad_rate_pct", 0.0),
    )
    if json_out:
        print(json.dumps(report, indent=2))
    else:
        status_lbl = "PASS" if report["ok"] else "FAIL"
        print(f"=== eBay Pre-Flight Listing Lint ({status_lbl}) ===")
        print(f"Title: {report['title'] or '(missing)'} | SKU: {report['sku'] or '(auto)'} | Photos: {report['photo_report'].get('count', 0)}")
        econ = report.get("economics")
        if econ:
            profit_bit = f" | Est. Profit: ${econ['net_profit']:.2f} (margin {econ['net_margin_pct']:.1f}%)" if econ["net_profit"] is not None else f" | Net Payout Margin: {econ['net_margin_pct']:.1f}%"
            print(f"Price: ${econ['item_price']:.2f} | eBay Fees: ${econ['total_fees']:.2f} | Net Payout: ${econ['net_payout']:.2f}{profit_bit}")
        for err in report["errors"]:
            print(f"  [ERROR] {err}")
        for warn in report["warnings"]:
            print(f"  [WARN]  {warn}")
        if not report["errors"] and not report["warnings"]:
            print("  All pre-flight checks passed cleanly.")
    if not report["ok"]:
        raise SystemExit(1)


def cmd_post(args) -> None:
    if getattr(args, "validate", False):
        cmd_validate(args)
        return

    json_out = bool(getattr(args, "json_out", False))
    try:
        item = build_listing_data(args)
    except ValueError as exc:
        _emit_cli_error(str(exc), json_out=json_out, code=1)

    # Validate required fields locally
    missing = [k for k in ("title", "description", "price") if item.get(k) in (None, "")]
    if missing:
        _emit_cli_error(f"Missing required listing field(s): {', '.join(missing)}", json_out=json_out, code=1)

    raw_price = item["price"]
    try:
        price_val = float(raw_price)
        if isinstance(raw_price, bool) or not math.isfinite(price_val) or price_val < 0.99:
            raise ValueError()
    except (TypeError, ValueError):
        _emit_cli_error(f"Price must be a finite number >= $0.99 (got {raw_price!r})", json_out=json_out, code=1)
    item["price"] = round(price_val, 2)

    qty = item.get("quantity", 1)
    if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
        _emit_cli_error(f"Quantity must be a positive integer >= 1 (got {qty!r})", json_out=json_out, code=1)

    title = str(item["title"]).strip()
    if len(title) > 80:
        if not json_out:
            print(f"[WARN] Title exceeds eBay's 80-char limit ({len(title)} chars); truncating cleanly.")
        title = title[:77].rstrip() + "..."
    item["title"] = title

    cond = str(item["condition"]).upper()
    if cond not in VALID_CONDITIONS:
        _emit_cli_error(f"Invalid condition '{cond}'. Valid values: {sorted(VALID_CONDITIONS)}", json_out=json_out, code=1)

    fulfillment_id = item.get("fulfillment_policy_id") or os.getenv("EBAY_FULFILLMENT_POLICY_ID", "").strip()
    payment_id = item.get("payment_policy_id") or os.getenv("EBAY_PAYMENT_POLICY_ID", "").strip()
    return_id = item.get("return_policy_id") or os.getenv("EBAY_RETURN_POLICY_ID", "").strip()
    location_key = item.get("merchant_location_key") or os.getenv("EBAY_MERCHANT_LOCATION_KEY", "").strip()
    category_id = str(item.get("category_id") or "").strip()

    base_dir = Path(args.file).resolve().parent if getattr(args, "file", None) else Path.cwd()
    raw_photos = item.get("photos", [])
    if not isinstance(raw_photos, list):
        _emit_cli_error("'photos' must be a list of file paths or URLs", json_out=json_out, code=1)
    image_urls = []
    local_photos = []
    for idx_p, p in enumerate(raw_photos):
        if not isinstance(p, str) or not p.strip():
            _emit_cli_error(f"Photo #{idx_p + 1} must be a non-empty string path or URL", json_out=json_out, code=1)
        p_str = p.strip()
        if p_str.startswith(("http://", "https://")):
            image_urls.append(p_str)
        else:
            lp = Path(p_str).expanduser()
            if not lp.is_absolute():
                lp = (base_dir / lp).resolve()
            local_photos.append(lp)

    raw_aspects = item.get("aspects")
    if raw_aspects is not None and not isinstance(raw_aspects, dict):
        _emit_cli_error("'aspects' must be a JSON object mapping aspect names to values", json_out=json_out, code=1)

    sku = str(item["sku"])
    inv_payload = {
        "availability": {
            "shipToLocationAvailability": {
                "quantity": int(item["quantity"]),
            }
        },
        "condition": cond,
        "product": {
            "title": title,
            "description": str(item["description"]).strip(),
            "imageUrls": image_urls + [f"<WILL_UPLOAD:{lp.name}>" for lp in local_photos],
        },
    }
    if item.get("condition_description"):
        inv_payload["conditionDescription"] = str(item["condition_description"]).strip()
    if raw_aspects:
        inv_payload["product"]["aspects"] = {
            str(k): ([str(x) for x in v] if isinstance(v, list) else [str(v)])
            for k, v in raw_aspects.items()
        }

    offer_payload = {
        "sku": sku,
        "marketplaceId": item["marketplace"],
        "format": "FIXED_PRICE",
        "availableQuantity": int(item["quantity"]),
        "categoryId": category_id or "<AUTO_OR_REQUIRED>",
        "listingDescription": str(item["description"]).strip(),
        "listingPolicies": {
            "fulfillmentPolicyId": fulfillment_id or "<REQUIRED>",
            "paymentPolicyId": payment_id or "<REQUIRED>",
            "returnPolicyId": return_id or "<REQUIRED>",
        },
        "pricingSummary": {
            "price": {
                "value": f"{float(item['price']):.2f}",
                "currency": item["currency"],
            }
        },
        "merchantLocationKey": location_key or "<REQUIRED>",
    }

    if args.dry_run:
        try:
            economics = calculate_ebay_fees_and_margin(
                float(item["price"]),
                fee_rate=_arg_float(args, "fee_rate", DEFAULT_EBAY_FEE_RATE),
                ad_rate_pct=_arg_float(args, "ad_rate_pct", 0.0),
                shipping_cost=_arg_float(args, "shipping_cost", 0.0),
                cost_basis=_arg_float(args, "cost_basis", None),
            )
        except ValueError as exc:
            _emit_cli_error(f"Economics calculation failed: {exc}", json_out=json_out, code=1)
        diff_report = None
        diff_against = getattr(args, "diff_against", None)
        if diff_against:
            diff_path = Path(diff_against)
            if not diff_path.is_file():
                _emit_cli_error(f"Diff baseline file not found: {diff_path}", json_out=json_out, code=1)
            try:
                base_doc = json.loads(diff_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                _emit_cli_error(f"Invalid JSON in diff baseline {diff_path}: {exc}", json_out=json_out, code=1)
            if not isinstance(base_doc, dict):
                _emit_cli_error(f"Diff baseline {diff_path} must contain a JSON object", json_out=json_out, code=1)
            cand_bundle = {"inventory_item": inv_payload, "offer": offer_payload}
            if "inventory_item" in base_doc or "offer" in base_doc:
                diff_report = diff_listing_payloads(base_doc, cand_bundle)
            else:
                diff_report = diff_listing_payloads(base_doc, item)
        if json_out:
            out_obj = {
                "ok": True,
                "dry_run": True,
                "mode": "draft" if args.draft_only else "publish",
                "env": "sandbox" if args.sandbox else "production",
                "sku": sku,
                "inventory_item": inv_payload,
                "offer": offer_payload,
                "economics": economics,
            }
            if diff_report is not None:
                out_obj["diff"] = diff_report
            print(json.dumps(out_obj, indent=2))
            return
        print("=== DRY RUN: VALIDATED PAYLOADS (NO API CALLS MADE) ===")
        print("\n[1] Inventory Item Payload (PUT /sell/inventory/v1/inventory_item/" + sku + "):")
        print(json.dumps(inv_payload, indent=2))
        print("\n[2] Offer Payload (POST /sell/inventory/v1/offer):")
        print(json.dumps(offer_payload, indent=2))
        print(f"\n[3] Estimated Economics: fees=${economics['total_fees']:.2f} | net_payout=${economics['net_payout']:.2f} | margin={economics['net_margin_pct']:.1f}%")
        if diff_report is not None:
            print(f"\n[4] Dry-Run Diff ({diff_report['changed_count']} change(s)):")
            for ch in diff_report["changes"]:
                print(f"  - {ch['path']} [{ch['change']}]: {ch['before']!r} -> {ch['after']!r}")
        print(f"\nMode: {'DRAFT ONLY' if args.draft_only else 'PUBLISH LIVE'} | Env: {'SANDBOX' if args.sandbox else 'PRODUCTION'}")
        return

    # Live API execution
    if not (fulfillment_id and payment_id and return_id and location_key):
        sys.exit(
            "Error: Missing eBay policy/location IDs. Set EBAY_FULFILLMENT_POLICY_ID, "
            "EBAY_PAYMENT_POLICY_ID, EBAY_RETURN_POLICY_ID, and EBAY_MERCHANT_LOCATION_KEY in .env "
            "(run `ebay_crosspost.py init-policies` to look them up)."
        )

    token = refresh_access_token(args.sandbox)
    ep = endpoints(args.sandbox)
    auth_h = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Language": "en-US",
    }

    # Auto-suggest categoryId if omitted
    if not category_id:
        q = urllib.parse.quote(title)
        _, _, cat_res = http_json(
            "GET",
            f"{ep['api']}/commerce/taxonomy/v1/category_tree/0/get_category_suggestions?q={q}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        suggs = cat_res.get("categorySuggestions", [])
        if not suggs:
            sys.exit("Error: Could not auto-detect categoryId. Pass --category-id explicitly.")
        category_id = str(suggs[0]["category"]["categoryId"])
        print(f"[CATEGORY] Auto-selected [{category_id}] {suggs[0]['category']['categoryName']}")
        offer_payload["categoryId"] = category_id

    # Upload local photos via Media API
    uploaded_urls = list(image_urls)
    for lp in local_photos:
        print(f"[MEDIA] Uploading {lp.name} to eBay Picture Services...")
        uploaded_urls.append(upload_local_image(token, lp, args.sandbox))
    if not uploaded_urls:
        sys.exit("Error: eBay requires at least 1 photo (--photos or `photos` list in JSON).")
    inv_payload["product"]["imageUrls"] = uploaded_urls

    # Step 1: Create or Replace Inventory Item
    print(f"[1/3] Creating Inventory Item SKU `{sku}`...")
    http_json(
        "PUT",
        f"{ep['api']}/sell/inventory/v1/inventory_item/{urllib.parse.quote(sku)}",
        headers=auth_h,
        body=inv_payload,
    )

    # Step 2: Create Offer
    print(f"[2/3] Creating Offer for `{sku}` @ ${float(item['price']):.2f}...")
    _, _, offer_res = http_json(
        "POST",
        f"{ep['api']}/sell/inventory/v1/offer",
        headers=auth_h,
        body=offer_payload,
    )
    offer_id = offer_res.get("offerId")
    if not offer_id:
        raise RuntimeError(f"Offer creation did not return an offerId: {offer_res}")
    print(f"      Staged Offer ID: {offer_id}")

    if args.draft_only:
        print(f"\n[DONE] Draft offer `{offer_id}` created in Seller Hub (not yet published).")
        return

    # Step 3: Publish Offer
    print(f"[3/3] Publishing Offer `{offer_id}` live to {item['marketplace']}...")
    _, _, pub_res = http_json(
        "POST",
        f"{ep['api']}/sell/inventory/v1/offer/{urllib.parse.quote(str(offer_id))}/publish",
        headers=auth_h,
    )
    listing_id = pub_res.get("listingId")
    print(f"\n[PUBLISHED ✅] Listing ID: {listing_id}")
    if listing_id:
        print(f"Live URL: {ep['itm_web']}/{listing_id}\n")


def trading_api_call(
    call_name: str,
    xml_body: str,
    token: str,
    sandbox: bool = False,
    retries: int = 3,
    backoff_base: float = 0.5,
    backoff_max: float = 8.0,
) -> ET.Element:
    ep = endpoints(sandbox)
    url = "https://api.sandbox.ebay.com/ws/api.dll" if sandbox else f"{ep['api']}/ws/api.dll"
    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        req = urllib.request.Request(
            url,
            data=xml_body.encode("utf-8"),
            headers={
                "X-EBAY-API-SITEID": "0",
                "X-EBAY-API-COMPATIBILITY-LEVEL": "1271",
                "X-EBAY-API-CALL-NAME": call_name,
                "X-EBAY-API-IAF-TOKEN": token,
                "Content-Type": "text/xml; charset=utf-8",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            return ET.fromstring(raw)
        except urllib.error.HTTPError as e:
            code = int(e.code)
            retry_after = e.headers.get("Retry-After") if e.headers else None
            e.close()
            if code in RETRYABLE_HTTP_CODES and attempt + 1 < attempts:
                delay = _retry_delay_seconds(attempt, backoff_base, backoff_max, retry_after)
                if delay > 0:
                    time.sleep(delay)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt + 1 < attempts:
                delay = _retry_delay_seconds(attempt, backoff_base, backoff_max)
                if delay > 0:
                    time.sleep(delay)
                continue
            raise
    raise RuntimeError(f"Unreachable retry exhaustion for Trading API {call_name}")


def _build_offer_put_payload(managed_offer: dict, price: float) -> dict:
    raw_pol = dict(managed_offer.get("listingPolicies") or {})
    clean_pol = {
        k: str(raw_pol[k]).strip()
        for k in ("fulfillmentPolicyId", "paymentPolicyId", "returnPolicyId")
        if raw_pol.get(k)
    }
    payload = {
        "availableQuantity": int(managed_offer.get("availableQuantity") or 1),
        "categoryId": str(managed_offer.get("categoryId") or ""),
        "listingDescription": str(managed_offer.get("listingDescription") or ""),
        "listingPolicies": clean_pol,
        "pricingSummary": {"price": {"value": f"{float(price):.2f}", "currency": "USD"}},
        "merchantLocationKey": str(
            managed_offer.get("merchantLocationKey")
            or os.getenv("EBAY_MERCHANT_LOCATION_KEY", "").strip()
        ),
    }
    if managed_offer.get("listingDuration"):
        payload["listingDuration"] = managed_offer["listingDuration"]
    if "hideBuyerDetails" in managed_offer:
        payload["hideBuyerDetails"] = bool(managed_offer["hideBuyerDetails"])
    return payload


def resolve_inventory_offer_for_item(token: str, item_id: str, sandbox: bool = False, sku_hint: str = "") -> dict | None:
    """Resolves the Sell Inventory API offer for an active eBay listing ID, if Inventory-managed."""
    ep = endpoints(sandbox)
    auth_h = {"Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Language": "en-US"}
    sku = str(sku_hint or "").strip()

    if not sku:
        try:
            xml_body = f"""<?xml version="1.0" encoding="utf-8"?>
<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">
  <ItemID>{item_id}</ItemID>
  <OutputSelector>Item.SKU</OutputSelector>
</GetItemRequest>"""
            root = trading_api_call("GetItem", xml_body, token, sandbox=sandbox)
            ns = {"e": "urn:ebay:apis:eBLBaseComponents"}
            sku = (root.findtext(".//e:Item/e:SKU", "", ns) or "").strip()
        except Exception:
            sku = ""

    def _find_offer_by_sku(target_sku: str) -> dict | None:
        if not target_sku:
            return None
        try:
            _, _, offers_res = http_json(
                "GET",
                f"{ep['api']}/sell/inventory/v1/offer?sku={urllib.parse.quote(target_sku)}",
                headers=auth_h,
            )
            for off in (offers_res.get("offers") or []):
                if str((off.get("listing") or {}).get("listingId") or "") == str(item_id):
                    return off
        except Exception:
            pass
        return None

    found = _find_offer_by_sku(sku)
    if not found:
        try:
            _, _, inv_res = http_json(
                "GET",
                f"{ep['api']}/sell/inventory/v1/inventory_item?limit=100",
                headers=auth_h,
            )
            for inv in (inv_res.get("inventoryItems") or []):
                cand_sku = str(inv.get("sku") or "").strip()
                if not cand_sku or cand_sku == sku:
                    continue
                found = _find_offer_by_sku(cand_sku)
                if found:
                    break
        except Exception:
            pass
    return found


def revise_listing_price(token: str, item_id: str, new_price: float, sandbox: bool = False) -> str:
    """Revises a live listing's price via Sell Inventory API (if SKU-managed) or Trading API."""
    if not re.fullmatch(r"\d{6,20}", str(item_id)):
        raise ValueError(f"Invalid eBay ItemID: {item_id}")
    if isinstance(new_price, bool) or not math.isfinite(float(new_price)):
        raise ValueError("Price must be a finite number")
    price_val = round(float(new_price), 2)
    if price_val < 0.99:
        raise ValueError("Price must be at least $0.99")

    ep = endpoints(sandbox)
    auth_h = {"Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Language": "en-US"}
    managed_offer = resolve_inventory_offer_for_item(token, str(item_id), sandbox=sandbox)
    if managed_offer and managed_offer.get("offerId"):
        offer_id = str(managed_offer["offerId"])
        offer_payload = _build_offer_put_payload(managed_offer, price=price_val)
        http_json(
            "PUT",
            f"{ep['api']}/sell/inventory/v1/offer/{urllib.parse.quote(offer_id)}",
            headers=auth_h,
            body=offer_payload,
        )
        return "inventory_api"

    xml_body = f"""<?xml version="1.0" encoding="utf-8"?>
<ReviseFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">
  <Item>
    <ItemID>{item_id}</ItemID>
    <StartPrice>{price_val:.2f}</StartPrice>
  </Item>
</ReviseFixedPriceItemRequest>"""
    root = trading_api_call("ReviseFixedPriceItem", xml_body, token, sandbox=sandbox)
    ns = {"e": "urn:ebay:apis:eBLBaseComponents"}
    ack = root.findtext("e:Ack", "", ns)
    if ack not in ("Success", "Warning"):
        err = root.findtext(".//e:Errors/e:LongMessage", "ReviseFixedPriceItem failed", ns)
        raise RuntimeError(err)
    return "trading_api"


def cmd_list(args) -> None:
    token = refresh_access_token(args.sandbox)
    xml_body = """<?xml version="1.0" encoding="utf-8"?>
<GetMyeBaySellingRequest xmlns="urn:ebay:apis:eBLBaseComponents">
  <ActiveList>
    <Include>true</Include>
    <Pagination><EntriesPerPage>50</EntriesPerPage><PageNumber>1</PageNumber></Pagination>
  </ActiveList>
  <OutputSelector>ActiveList.ItemArray.Item.ItemID</OutputSelector>
  <OutputSelector>ActiveList.ItemArray.Item.SKU</OutputSelector>
  <OutputSelector>ActiveList.ItemArray.Item.Title</OutputSelector>
  <OutputSelector>ActiveList.ItemArray.Item.SellingStatus.CurrentPrice</OutputSelector>
  <OutputSelector>ActiveList.ItemArray.Item.QuantityAvailable</OutputSelector>
  <OutputSelector>ActiveList.ItemArray.Item.WatchCount</OutputSelector>
</GetMyeBaySellingRequest>"""
    root = trading_api_call("GetMyeBaySelling", xml_body, token, sandbox=args.sandbox)
    ns = {"e": "urn:ebay:apis:eBLBaseComponents"}
    items = root.findall(".//e:ActiveList/e:ItemArray/e:Item", ns)
    print(f"\nActive eBay Listings ({len(items)}):\n")
    for it in items:
        iid = it.findtext("e:ItemID", "", ns)
        sku = (it.findtext("e:SKU", "", ns) or "").strip()
        px = float(it.findtext("e:SellingStatus/e:CurrentPrice", "0", ns) or 0)
        qty = int(it.findtext("e:QuantityAvailable", "1", ns) or 1)
        watches = int(it.findtext("e:WatchCount", "0", ns) or 0)
        title = it.findtext("e:Title", "", ns)
        mode = f"INVENTORY ({sku})" if sku else "TRADING"
        print(f"  [{iid}] ${px:7.2f} | qty={qty} | watchers={watches} | {mode} | {title}")


def cmd_revise_price(args) -> None:
    token = refresh_access_token(args.sandbox)
    mode = revise_listing_price(token, args.item_id, args.price, sandbox=args.sandbox)
    print(f"[OK] Updated listing {args.item_id} -> ${float(args.price):.2f} via {mode}")


def cmd_auto_drop(args) -> None:
    json_out = bool(getattr(args, "json_out", False))
    state_path = Path(args.state_file)
    if not state_path.is_file():
        _emit_cli_error(f"State file not found: {state_path}", json_out=json_out, code=1)
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _emit_cli_error(f"Invalid JSON in state file {state_path}: {exc}", json_out=json_out, code=1)
    if not isinstance(state, dict):
        _emit_cli_error(f"State file {state_path} must contain a JSON object", json_out=json_out, code=1)
    raw_pct = state.get("drop_pct", 0.05)
    try:
        if isinstance(raw_pct, bool):
            raise ValueError()
        pct = float(raw_pct)
        if not math.isfinite(pct) or pct < 0.0 or pct >= 1.0:
            raise ValueError()
    except (TypeError, ValueError):
        _emit_cli_error(f"Invalid drop_pct in state file: {raw_pct!r} (must be finite in [0.0, 1.0))", json_out=json_out, code=1)
    round_whole = bool(state.get("round_to_whole_dollar", False))
    token = None if not args.apply else refresh_access_token(args.sandbox)

    raw_items = state.get("items", [])
    if not isinstance(raw_items, list):
        _emit_cli_error("State file 'items' must be a JSON list", json_out=json_out, code=1)

    changed = False
    diffs: list[dict] = []
    try:
        for idx, it in enumerate(raw_items):
            if not isinstance(it, dict):
                _emit_cli_error(f"State item #{idx + 1} must be an object", json_out=json_out, code=1)
            if not it.get("active", True):
                continue
            try:
                raw_cur = it["current_price"]
                raw_floor = it.get("min_floor_price", 1.0)
                if isinstance(raw_cur, bool) or isinstance(raw_floor, bool):
                    raise ValueError("price values must be numeric, not boolean")
                cur = float(raw_cur)
                floor_px = float(raw_floor)
                if not math.isfinite(cur) or cur < 0 or not math.isfinite(floor_px) or floor_px < 0:
                    raise ValueError("price values must be finite and non-negative")
            except (KeyError, TypeError, ValueError) as exc:
                _emit_cli_error(f"Invalid price in state item #{idx + 1}: {exc}", json_out=json_out, code=1)
            raw_next = cur * (1.0 - pct)
            nxt = float(round(raw_next)) if round_whole else round(raw_next, 2)
            nxt = max(floor_px, nxt)
            econ_before = calculate_ebay_fees_and_margin(cur)
            econ_after = calculate_ebay_fees_and_margin(nxt)
            entry = {
                "ebay_id": str(it.get("ebay_id") or ""),
                "name": str(it.get("name") or ""),
                "current_price": cur,
                "next_price": nxt,
                "delta": round(nxt - cur, 2),
                "min_floor_price": floor_px,
                "net_payout_before": econ_before["net_payout"],
                "net_payout_after": econ_after["net_payout"],
                "action": "skip_floor" if nxt >= cur else ("apply" if args.apply else "dry_run"),
            }
            if nxt >= cur:
                diffs.append(entry)
                if not json_out:
                    print(f"[SKIP] {it.get('ebay_id')} ({it.get('name')}): at floor ${cur:.2f}")
                continue
            if not args.apply:
                diffs.append(entry)
                if not json_out:
                    print(f"[DRY-RUN] {it.get('ebay_id')} ({it.get('name')}): ${cur:.2f} -> ${nxt:.2f} (net ${econ_before['net_payout']:.2f} -> ${econ_after['net_payout']:.2f})")
                continue
            mode = revise_listing_price(token, str(it["ebay_id"]), nxt, sandbox=args.sandbox)
            it["current_price"] = nxt
            entry["mode"] = mode
            diffs.append(entry)
            changed = True
            if not json_out:
                print(f"[DROPPED] {it.get('ebay_id')} ({it.get('name')}): ${cur:.2f} -> ${nxt:.2f} ({mode})")
    finally:
        if args.apply and changed:
            state["last_drop_date"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            tmp_path = state_path.with_name(f".{state_path.name}.tmp.{os.getpid()}")
            try:
                tmp_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp_path, state_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

    if json_out:
        print(json.dumps({"ok": True, "applied": bool(args.apply), "drop_pct": pct, "items": diffs}, indent=2))


def _extract_ebayimg_hash(url: str) -> str | None:
    u = html_mod.unescape(str(url or "")).strip()
    if not u:
        return None
    if "imageUrl=" in u:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
        if qs.get("imageUrl"):
            u = urllib.parse.unquote(qs["imageUrl"][0])
    if "/thumbs/images/g/" in u and "s-l115" in u:
        return None
    if "$_0.PNG" in u.upper():
        return None
    m_b64 = re.search(r"/00/s/([A-Za-z0-9+/=_-]+)/z/([A-Za-z0-9~_-]+)/", u)
    if m_b64:
        b64_dim, img_hash = m_b64.group(1), m_b64.group(2)
        try:
            pad = "=" * ((4 - len(b64_dim) % 4) % 4)
            dim_s = base64.b64decode(b64_dim + pad).decode("ascii", errors="ignore").upper()
            dm = re.match(r"^(\d+)X(\d+)$", dim_s)
            if dm and (int(dm.group(1)) < 100 or int(dm.group(2)) < 100):
                return None
        except Exception:
            pass
        if len(img_hash) >= 12:
            return img_hash
    m_g = re.search(r"ebayimg\.com/(?:thumbs/)?images/g/([A-Za-z0-9~_-]+)/", u)
    if m_g and len(m_g.group(1)) >= 12:
        return m_g.group(1)
    return None


def _detect_image_dims(data: bytes) -> tuple[str | None, int, int]:
    if len(data) < 10:
        return None, 0, 0
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if len(data) < 24 or data[12:16] != b"IHDR":
            return None, 0, 0
        w, h = struct.unpack(">II", data[16:24])
        return ("png", w, h) if (w > 0 and h > 0) else (None, 0, 0)
    if data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        return ("gif", w, h) if (w > 0 and h > 0) else (None, 0, 0)
    if len(data) >= 25 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return ("webp", w, h) if (w > 0 and h > 0) else (None, 0, 0)
        if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            raw_w, raw_h = struct.unpack("<HH", data[26:30])
            w, h = raw_w & 0x3FFF, raw_h & 0x3FFF
            return ("webp", w, h) if (w > 0 and h > 0) else (None, 0, 0)
        if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = struct.unpack("<I", data[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return ("webp", w, h) if (w > 0 and h > 0) else (None, 0, 0)
        return None, 0, 0
    if data[:2] == b"\xff\xd8":
        i, n = 2, len(data)
        while i + 2 <= n:
            if data[i] != 0xFF:
                return None, 0, 0
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker == 0xDA or marker == 0xD9:
                break
            if marker in (0xD8, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seglen = struct.unpack(">H", data[i : i + 2])[0]
            if seglen < 2 or i + seglen > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                    return ("jpg", w, h) if (w > 0 and h > 0) else (None, 0, 0)
                break
            i += seglen
        return None, 0, 0
    return None, 0, 0


def _html_to_plain(raw_html: str) -> str:
    txt = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", str(raw_html or ""))
    txt = re.sub(r"(?i)<br\s*/?>", "\n", txt)
    txt = re.sub(r"(?i)</(?:p|div|h[1-6]|tr|section|article|table)>", "\n", txt)
    txt = re.sub(r"(?i)<li[^>]*>", "\n- ", txt)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = html_mod.unescape(txt)
    lines = [re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in txt.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(ln for ln in lines if ln)).strip()


def _parse_local_eml_dir(eml_dir: Path, owner_uid: str) -> dict[str, dict]:
    """Parses exported local .eml eBay purchase receipts for historical ItemIDs, prices, and image hashes."""
    found: dict[str, dict] = {}
    if not eml_dir.is_dir():
        return found
    cutoff_re = re.compile(
        r"(?:More items to consider|Similar sponsored items|People who viewed|People also viewed|Things you.?ll love)",
        re.I,
    )
    for eml_path in sorted(eml_dir.rglob("*.eml")):
        try:
            msg = email.message_from_bytes(eml_path.read_bytes())
            subj = str(msg.get("Subject") or "")
            subj_l = subj.lower()
            if any(b in subj_l for b in ("you made the sale", "you got paid", "your item sold", "payout", "outbid", "submitted an offer")):
                continue
            date_iso = None
            if msg.get("Date"):
                try:
                    dt = email.utils.parsedate_to_datetime(msg.get("Date"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    date_iso = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                except Exception:
                    pass
            html_body = ""
            txt_body = ""
            if msg.is_multipart():
                for part in msg.walk():
                    ct = part.get_content_type()
                    raw = part.get_payload(decode=True)
                    if not raw:
                        continue
                    dec = raw.decode(part.get_content_charset() or "utf-8", errors="replace")
                    if ct == "text/html":
                        html_body += "\n" + dec
                    elif ct == "text/plain":
                        txt_body += "\n" + dec
            else:
                raw = msg.get_payload(decode=True) or b""
                dec = raw.decode(msg.get_content_charset() or "utf-8", errors="replace")
                if msg.get_content_type() == "text/html":
                    html_body = dec
                else:
                    txt_body = dec
            if html_body:
                mc = cutoff_re.search(html_body)
                if mc:
                    html_body = html_body[: mc.start()]
            plain = _html_to_plain(html_body) if html_body else txt_body
            iids = list(dict.fromkeys(re.findall(r"(?:itemid=|itm/|Item(?:\s+ID|\s+number)?\s*:?\s*|\()(\d{11,14})", html_body + "\n" + plain, flags=re.I)))
            hashes = []
            for src in re.findall(r'src=["\'](https?://[^"\']+)["\']', html_body, flags=re.I):
                if "ebayimg" in src or "svcs.ebay.com/imageser" in src:
                    h = _extract_ebayimg_hash(src)
                    if h and h not in hashes:
                        hashes.append(h)
            mp = re.search(r"(?:Price|Total):\s*\n?\s*(?:US\s*)?\$([\d,]+\.\d{2})", plain, flags=re.I)
            px = round(float(mp.group(1).replace(",", "")), 2) if mp else None
            ms = re.search(r"Seller:\s*\n?\s*(?:Member id\s*\n?\s*)?([A-Za-z0-9._\-$*]{2,40})", plain, flags=re.I)
            seller = ms.group(1).strip() if ms else ""
            if seller and owner_uid and seller.lower() == owner_uid.lower():
                continue
            for iid in iids:
                rec = found.setdefault(iid, {
                    "item_id": iid,
                    "title": "",
                    "purchase_date": date_iso,
                    "purchase_price": px,
                    "seller_user_id": seller,
                    "candidate_images": [],
                    "sources": ["local_eml"],
                })
                if date_iso and (not rec["purchase_date"] or date_iso < rec["purchase_date"]):
                    rec["purchase_date"] = date_iso
                if px is not None and rec["purchase_price"] is None:
                    rec["purchase_price"] = px
                if seller and not rec["seller_user_id"]:
                    rec["seller_user_id"] = seller
                if len(iids) == 1:
                    for h in hashes:
                        if h not in rec["candidate_images"]:
                            rec["candidate_images"].append(h)
        except Exception:
            continue
    return found


def cmd_archive_purchases(args) -> None:
    """Archives purchased eBay items (Orders, WonList, Feedback history, optional .eml dir, GetItem & s-l1600 photos) locally."""
    token = refresh_access_token(args.sandbox)
    ns = {"e": "urn:ebay:apis:eBLBaseComponents"}
    out_dir = Path(args.out_dir).expanduser().resolve()
    items_dir = out_dir / "items"
    items_dir.mkdir(parents=True, exist_ok=True)

    # Identify owner UserID to guarantee sold items are never archived as purchases
    u_root = trading_api_call(
        "GetUser",
        '<?xml version="1.0" encoding="utf-8"?><GetUserRequest xmlns="urn:ebay:apis:eBLBaseComponents"><OutputSelector>User.UserID</OutputSelector></GetUserRequest>',
        token,
        sandbox=args.sandbox,
    )
    owner_uid = (u_root.findtext(".//e:User/e:UserID", "", ns) or "").strip()
    print(f"[ARCHIVE] Authenticated eBay account: {owner_uid or '(unknown)'}")

    records: dict[str, dict] = {}
    sold_denylist: set[str] = set()

    def ensure_rec(iid: str) -> dict:
        return records.setdefault(iid, {
            "purchase_key": iid,
            "item_id": iid,
            "title": "",
            "purchase_date": None,
            "purchase_price": None,
            "shipping_cost": None,
            "total_paid": None,
            "quantity": 1,
            "seller_user_id": "",
            "order_numbers": [],
            "category_id": "",
            "category_name": "",
            "condition_id": "",
            "condition": "",
            "condition_label": "",
            "condition_description": "",
            "aspects": {},
            "description_html": "",
            "ebay_url": f"{endpoints(args.sandbox)['itm_web']}/{iid}",
            "candidate_images": [],
            "sources": [],
        })

    # 1. GetOrders (Buyer, last 89 days)
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=min(89, max(1, int(args.days))))
    page = 1
    while True:
        xml_ord = f"""<?xml version="1.0" encoding="utf-8"?>
<GetOrdersRequest xmlns="urn:ebay:apis:eBLBaseComponents">
  <CreateTimeFrom>{start.strftime("%Y-%m-%dT%H:%M:%SZ")}</CreateTimeFrom>
  <CreateTimeTo>{now.strftime("%Y-%m-%dT%H:%M:%SZ")}</CreateTimeTo>
  <OrderRole>Buyer</OrderRole>
  <DetailLevel>ReturnAll</DetailLevel>
  <Pagination><EntriesPerPage>100</EntriesPerPage><PageNumber>{page}</PageNumber></Pagination>
</GetOrdersRequest>"""
        root = trading_api_call("GetOrders", xml_ord, token, sandbox=args.sandbox)
        if root.findtext("e:Ack", "", ns) not in ("Success", "Warning"):
            break
        orders = root.findall(".//e:OrderArray/e:Order", ns)
        for order in orders:
            eoid = (order.findtext("e:ExtendedOrderID", "", ns) or order.findtext("e:OrderID", "", ns) or "").strip()
            created = (order.findtext("e:CreatedTime", "", ns) or "")[:19]
            if created:
                created += "Z"
            seller_u = (order.findtext("e:SellerUserID", "", ns) or "").strip()
            ord_ship = order.findtext("e:ShippingServiceSelected/e:ShippingServiceCost", "", ns)
            ord_tot = order.findtext("e:Total", "", ns)
            txs = order.findall(".//e:TransactionArray/e:Transaction", ns)
            for tx in txs:
                it = tx.find("e:Item", ns)
                if it is None:
                    continue
                iid = (it.findtext("e:ItemID", "", ns) or "").strip()
                if not iid:
                    continue
                rec = ensure_rec(iid)
                if "ebay_orders_api" not in rec["sources"]:
                    rec["sources"].append("ebay_orders_api")
                rec["title"] = (it.findtext("e:Title", "", ns) or rec["title"]).strip()
                if created and (not rec["purchase_date"] or created < rec["purchase_date"]):
                    rec["purchase_date"] = created
                tx_px = tx.findtext("e:TransactionPrice", "", ns)
                if tx_px:
                    rec["purchase_price"] = round(float(tx_px), 2)
                if ord_ship and len(txs) == 1:
                    rec["shipping_cost"] = round(float(ord_ship), 2)
                if ord_tot and len(txs) == 1:
                    rec["total_paid"] = round(float(ord_tot), 2)
                rec["quantity"] = max(rec["quantity"], int(tx.findtext("e:QuantityPurchased", "1", ns) or 1))
                rec["seller_user_id"] = (it.findtext("e:Seller/e:UserID", "", ns) or seller_u or rec["seller_user_id"]).strip()
                if eoid and eoid not in rec["order_numbers"]:
                    rec["order_numbers"].append(eoid)
        tp = int(root.findtext(".//e:PaginationResult/e:TotalNumberOfPages", "1", ns) or 1)
        if page >= tp or not orders:
            break
        page += 1
    print(f"[1/4] GetOrders (Buyer, {args.days}d): {len(records)} item(s)")

    # 2. GetFeedback historical buyer transactions (unless --skip-feedback)
    if not args.skip_feedback:
        for ftype in ("FeedbackReceivedAsSeller", "FeedbackReceivedAsBuyer", "FeedbackLeft"):
            page = 1
            while True:
                xml_fb = f"""<?xml version="1.0" encoding="utf-8"?>
<GetFeedbackRequest xmlns="urn:ebay:apis:eBLBaseComponents">
  <DetailLevel>ReturnAll</DetailLevel>
  <FeedbackType>{ftype}</FeedbackType>
  <Pagination><EntriesPerPage>200</EntriesPerPage><PageNumber>{page}</PageNumber></Pagination>
</GetFeedbackRequest>"""
                root = trading_api_call("GetFeedback", xml_fb, token, sandbox=args.sandbox)
                if root.findtext("e:Ack", "", ns) not in ("Success", "Warning"):
                    break
                entries = root.findall(".//e:FeedbackDetailArray/e:FeedbackDetail", ns)
                for fd in entries:
                    iid = (fd.findtext("e:ItemID", "", ns) or "").strip()
                    if not iid:
                        continue
                    role_l = (fd.findtext("e:Role", "", ns) or "").strip().lower()
                    if ftype == "FeedbackReceivedAsSeller" or (ftype == "FeedbackLeft" and role_l == "buyer"):
                        if iid not in records:
                            sold_denylist.add(iid)
                        continue
                    if ftype == "FeedbackLeft" and role_l != "seller":
                        continue
                    rec = ensure_rec(iid)
                    if "ebay_feedback_api" not in rec["sources"]:
                        rec["sources"].append("ebay_feedback_api")
                    ct = (fd.findtext("e:CommentTime", "", ns) or "")[:19]
                    if ct:
                        ct += "Z"
                        if not rec["purchase_date"]:
                            rec["purchase_date"] = ct
                    cu = (fd.findtext("e:CommentingUser", "", ns) or "").strip()
                    if cu and not rec["seller_user_id"]:
                        rec["seller_user_id"] = cu
                    ft = (fd.findtext("e:ItemTitle", "", ns) or "").strip()
                    if ft and not rec["title"]:
                        rec["title"] = ft
                    fp = fd.findtext("e:ItemPrice", "", ns)
                    if fp and rec["purchase_price"] is None:
                        rec["purchase_price"] = round(float(fp), 2)
                tp = int(root.findtext(".//e:PaginationResult/e:TotalNumberOfPages", "1", ns) or 1)
                if page >= tp or not entries:
                    break
                page += 1
        print(f"[2/4] GetFeedback buyer history merged: {len(records)} unique purchased item(s)")

    # 3. Optional local .eml receipt directory
    if args.eml_dir:
        eml_items = _parse_local_eml_dir(Path(args.eml_dir).expanduser(), owner_uid)
        for iid, er in eml_items.items():
            if iid in sold_denylist:
                continue
            rec = ensure_rec(iid)
            if "local_eml" not in rec["sources"]:
                rec["sources"].append("local_eml")
            if er.get("purchase_date") and (not rec["purchase_date"] or er["purchase_date"] < rec["purchase_date"]):
                rec["purchase_date"] = er["purchase_date"]
            if er.get("purchase_price") is not None and rec["purchase_price"] is None:
                rec["purchase_price"] = er["purchase_price"]
            if er.get("seller_user_id") and not rec["seller_user_id"]:
                rec["seller_user_id"] = er["seller_user_id"]
            for h in er.get("candidate_images") or []:
                if h not in rec["candidate_images"]:
                    rec["candidate_images"].append(h)
        print(f"[3/4] Local .eml receipts parsed: {len(records)} total unique item(s)")

    # 4. Parallel GetItem enrichment + full-resolution s-l1600 local download
    workers = max(1, min(16, int(args.workers)))

    def enrich_and_save(rec: dict) -> dict | None:
        iid = rec["item_id"]
        try:
            gi_xml = f"""<?xml version="1.0" encoding="utf-8"?>
<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">
  <ItemID>{iid}</ItemID>
  <DetailLevel>ReturnAll</DetailLevel>
  <IncludeItemSpecifics>true</IncludeItemSpecifics>
</GetItemRequest>"""
            root = trading_api_call("GetItem", gi_xml, token, sandbox=args.sandbox)
            if root.findtext("e:Ack", "", ns) in ("Success", "Warning"):
                it = root.find("e:Item", ns)
                if it is not None:
                    seller = (it.findtext("e:Seller/e:UserID", "", ns) or "").strip()
                    if owner_uid and seller.lower() == owner_uid.lower():
                        return None
                    if "ebay_getitem_api" not in rec["sources"]:
                        rec["sources"].append("ebay_getitem_api")
                    rec["title"] = (it.findtext("e:Title", "", ns) or rec["title"]).strip()
                    rec["description_html"] = (it.findtext("e:Description", "", ns) or "").strip()
                    rec["category_id"] = (it.findtext("e:PrimaryCategory/e:CategoryID", "", ns) or "").strip()
                    rec["category_name"] = (it.findtext("e:PrimaryCategory/e:CategoryName", "", ns) or "").strip()
                    cid = (it.findtext("e:ConditionID", "", ns) or "").strip()
                    rec["condition_id"] = cid
                    rec["condition"] = CONDITION_ID_TO_ENUM.get(cid, "")
                    rec["condition_label"] = (it.findtext("e:ConditionDisplayName", "", ns) or "").strip()
                    rec["condition_description"] = (it.findtext("e:ConditionDescription", "", ns) or "").strip()
                    if seller and not rec["seller_user_id"]:
                        rec["seller_user_id"] = seller
                    cpx = it.findtext("e:SellingStatus/e:CurrentPrice", "", ns)
                    if cpx and rec["purchase_price"] is None:
                        rec["purchase_price"] = round(float(cpx), 2)
                    for nvl in it.findall(".//e:ItemSpecifics/e:NameValueList", ns):
                        n = (nvl.findtext("e:Name", "", ns) or "").strip()
                        vals = [(v.text or "").strip() for v in nvl.findall("e:Value", ns) if (v.text or "").strip()]
                        if n and vals:
                            rec["aspects"][n] = vals
                    pics = [(p.text or "").strip() for p in it.findall(".//e:PictureDetails/e:PictureURL", ns) if (p.text or "").strip()]
                    if pics:
                        rec["candidate_images"] = pics + [c for c in rec["candidate_images"] if c not in pics]
        except Exception:
            pass

        if owner_uid and rec["seller_user_id"].lower() == owner_uid.lower():
            return None

        title = rec["title"] or f"eBay Item #{iid}"
        rec["title"] = title
        d_pref = (rec["purchase_date"] or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_pref):
            d_pref = "undated"
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", title.lower()).strip("-")[:44].rstrip("-") or "item"
        folder = items_dir / f"{d_pref}_{iid}_{slug}"
        img_dir = folder / "images"
        img_dir.mkdir(parents=True, exist_ok=True)

        local_images = []
        cdn_urls = []
        if not args.skip_images:
            seen_sha = set()
            seen_h = set()
            idx_i = 1
            for cand in rec["candidate_images"][:24]:
                h = _extract_ebayimg_hash(cand) if cand.startswith("http") else cand
                if h and h in seen_h:
                    continue
                if h:
                    seen_h.add(h)
                try_urls = [
                    f"https://i.ebayimg.com/images/g/{h}/s-l1600.jpg",
                    f"https://i.ebayimg.com/images/g/{h}/s-l1600.webp",
                    f"https://i.ebayimg.com/images/g/{h}/s-l500.jpg",
                ] if h else [cand]
                if cand.startswith("http") and cand not in try_urls:
                    try_urls.append(cand)
                for u in try_urls:
                    try:
                        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
                        with urllib.request.urlopen(req, timeout=18) as resp:
                            raw = resp.read(16 * 1024 * 1024)
                        ext, w, hh = _detect_image_dims(raw)
                        if not ext or len(raw) < 2500 or w < 64 or hh < 64:
                            continue
                        sha = hashlib.sha256(raw).hexdigest()
                        if sha in seen_sha:
                            break
                        seen_sha.add(sha)
                        fn = f"{idx_i:02d}.{ext}"
                        (img_dir / fn).write_bytes(raw)
                        idx_i += 1
                        cdn_urls.append(u)
                        local_images.append({"filename": fn, "width": w, "height": hh, "bytes": len(raw), "sha256": sha, "source_url": u})
                        break
                    except Exception:
                        continue

        desc_html = rec["description_html"] or f"<p>{html_mod.escape(title)}</p>"
        (folder / "description.html").write_text(desc_html, encoding="utf-8")
        (folder / "description.txt").write_text(_html_to_plain(desc_html), encoding="utf-8")
        meta = {
            **{k: v for k, v in rec.items() if k not in ("candidate_images", "description_html")},
            "folder": folder.name,
            "local_dir": str(folder),
            "images": local_images,
            "image_count": len(local_images),
            "cdn_image_urls": cdn_urls,
            "has_original_description": bool(rec["description_html"]),
            "archived_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        (folder / "metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return {
            "purchase_key": iid,
            "item_id": iid,
            "folder": folder.name,
            "title": title,
            "purchase_date": rec["purchase_date"],
            "year": (rec["purchase_date"] or "")[:4] or "Unknown",
            "purchase_price": rec["purchase_price"],
            "shipping_cost": rec["shipping_cost"],
            "total_paid": rec["total_paid"],
            "quantity": rec["quantity"],
            "seller_user_id": rec["seller_user_id"],
            "order_number": rec["order_numbers"][0] if rec["order_numbers"] else "",
            "category_id": rec["category_id"],
            "category_name": rec["category_name"],
            "condition": rec["condition"],
            "condition_label": rec["condition_label"],
            "aspects": rec["aspects"],
            "ebay_url": rec["ebay_url"],
            "image_files": [im["filename"] for im in local_images],
            "image_count": len(local_images),
            "cdn_image_urls": cdn_urls[:12],
            "sources": rec["sources"],
        }

    print(f"[4/4] Enriching {len(records)} item(s) via GetItem & downloading full-res images ({workers} workers)...")
    archived: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(enrich_and_save, records.values()):
            if res:
                archived.append(res)

    archived.sort(key=lambda x: (x.get("purchase_date") or "0000-00-00", x["item_id"]), reverse=True)
    idx_doc = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "account": owner_uid,
        "total_items": len(archived),
        "items_with_images": sum(1 for x in archived if x["image_count"] > 0),
        "total_images": sum(x["image_count"] for x in archived),
        "items": archived,
    }
    (out_dir / "purchases_index.json").write_text(json.dumps(idx_doc, indent=2), encoding="utf-8")
    with (out_dir / "purchases.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["Purchase Date", "Item ID", "Order Number", "Title", "Purchase Price", "Seller", "Category", "Condition", "Image Count", "Local Folder", "eBay URL"])
        for it in archived:
            w.writerow([
                it.get("purchase_date") or "", it["item_id"], it.get("order_number") or "", it["title"],
                f"{it['purchase_price']:.2f}" if it.get("purchase_price") is not None else "",
                it.get("seller_user_id") or "", it.get("category_name") or "", it.get("condition_label") or it.get("condition") or "",
                it["image_count"], str(items_dir / it["folder"]), it["ebay_url"],
            ])
    print(f"\n[DONE] Archived {idx_doc['total_items']} purchased items ({idx_doc['items_with_images']} with photos, {idx_doc['total_images']} images) -> {out_dir}")


def cmd_resell(args) -> None:
    """Stages or publishes a resale eBay listing directly from an archived purchase directory."""
    item_dir = Path(args.item_dir).expanduser().resolve()
    meta_file = item_dir / "metadata.json"
    if not meta_file.is_file():
        sys.exit(f"Error: metadata.json not found in {item_dir}")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    img_dir = item_dir / "images"
    local_photos = sorted(
        [str(p) for p in img_dir.iterdir() if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif")]
    )[:12] if img_dir.is_dir() else []
    if not local_photos and not meta.get("cdn_image_urls"):
        sys.exit(f"Error: No images found in {img_dir}. Add at least one photo before reselling.")

    desc_html = (item_dir / "description.html").read_text(encoding="utf-8") if (item_dir / "description.html").is_file() else f"<p>{html_mod.escape(meta.get('title', ''))}</p>"
    orig_price = meta.get("purchase_price") or meta.get("total_paid") or 25.0
    raw_price = args.price if args.price is not None else orig_price
    try:
        if isinstance(raw_price, bool):
            raise ValueError("price must be numeric, not boolean")
        price = float(raw_price)
        if not math.isfinite(price) or price < 0.99:
            raise ValueError("price must be a finite number >= $0.99")
    except (TypeError, ValueError) as exc:
        sys.exit(f"Error: Invalid resale price {raw_price!r}: {exc}")
    qty = int(args.quantity) if args.quantity is not None else 1
    if qty < 1:
        sys.exit(f"Error: Quantity must be >= 1 (got {qty})")
    cond = (args.condition or meta.get("condition") or "USED_EXCELLENT").upper()
    if cond == "NEW" and not args.condition:
        cond = "USED_EXCELLENT"

    listing_payload = {
        "title": (args.title or meta.get("title") or "")[:80],
        "description": desc_html,
        "price": round(price, 2),
        "condition": cond,
        "condition_description": args.condition_description or meta.get("condition_description") or "",
        "category_id": args.category_id or meta.get("category_id") or "",
        "sku": args.sku or f"RESELL-{str(meta.get('item_id') or '')[-10:]}-{uuid.uuid4().hex[:6].upper()}",
        "quantity": qty,
        "aspects": meta.get("aspects") or {},
        "photos": local_photos or list(meta.get("cdn_image_urls") or [])[:12],
    }

    tmp_json = item_dir / ".resell_payload.tmp.json"
    try:
        tmp_json.write_text(json.dumps(listing_payload, indent=2), encoding="utf-8")
        post_args = argparse.Namespace(
            file=str(tmp_json),
            title=None,
            description=None,
            price=None,
            condition=None,
            category_id=None,
            sku=None,
            quantity=None,
            photos=None,
            draft_only=bool(args.draft_only),
            dry_run=bool(args.dry_run),
            sandbox=bool(args.sandbox),
        )
        cmd_post(post_args)
    finally:
        if tmp_json.exists():
            tmp_json.unlink()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Cross-post listings to eBay via official Sell Inventory + Media REST APIs")
    parser.add_argument("--env-file", default=".env", help="Path to .env file (default: .env)")
    parser.add_argument("--sandbox", action="store_true", help="Use eBay Sandbox endpoints instead of Production")
    parser.add_argument("--validate", action="store_true", help="Run offline pre-flight listing linter (pair with --file)")
    parser.add_argument("--file", default=None, help="Listing JSON file when using top-level --validate")
    parser.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON output")
    parser.add_argument("--cost-basis", type=float, default=None, help="Optional item cost basis (USD) for net-margin calculation")
    parser.add_argument("--shipping-cost", type=float, default=0.0, help="Optional seller shipping cost (USD) for net-margin calculation")
    parser.add_argument("--fee-rate", type=float, default=DEFAULT_EBAY_FEE_RATE, help="Estimated eBay Final Value Fee rate (default: 0.1325)")
    parser.add_argument("--ad-rate-pct", type=float, default=0.0, help="Optional promoted listing ad rate percentage")
    parser.add_argument("--version", action="version", version=f"ebay-crossposter {VERSION}")

    sub = parser.add_subparsers(dest="cmd", required=False)

    p_val = sub.add_parser("validate", help="Run offline pre-flight listing linter, photo validation, and fee/margin preview")
    p_val.add_argument("--file", default=argparse.SUPPRESS, help="Path to listing JSON file (see listing.example.json)")
    p_val.add_argument("--title", help="Listing title (max 80 chars)")
    p_val.add_argument("--description", help="Listing description text or HTML")
    p_val.add_argument("--price", type=float, help="Fixed price (USD)")
    p_val.add_argument("--condition", help="eBay condition enum (e.g., USED_EXCELLENT, NEW)")
    p_val.add_argument("--category-id", help="eBay categoryId")
    p_val.add_argument("--sku", help="Custom SKU")
    p_val.add_argument("--quantity", type=int, help="Available quantity (default: 1)")
    p_val.add_argument("--photos", nargs="+", help="Local image file paths or HTTPS URLs")
    p_val.add_argument("--cost-basis", type=float, default=argparse.SUPPRESS)
    p_val.add_argument("--shipping-cost", type=float, default=argparse.SUPPRESS)
    p_val.add_argument("--fee-rate", type=float, default=argparse.SUPPRESS)
    p_val.add_argument("--ad-rate-pct", type=float, default=argparse.SUPPRESS)
    p_val.add_argument("--json", dest="json_out", action="store_true", default=argparse.SUPPRESS)
    p_val.set_defaults(func=cmd_validate)

    p_auth = sub.add_parser("auth-url", help="Print eBay OAuth2 user consent URL")
    p_auth.add_argument("--client-id")
    p_auth.add_argument("--ru-name")
    p_auth.set_defaults(func=cmd_auth_url)

    p_ex = sub.add_parser("exchange-code", help="Exchange OAuth authorization code for refresh token")
    p_ex.add_argument("code", help="The `code` query parameter returned by eBay redirect")
    p_ex.add_argument("--client-id")
    p_ex.add_argument("--client-secret")
    p_ex.add_argument("--ru-name")
    p_ex.set_defaults(func=cmd_exchange_code)

    p_pol = sub.add_parser("init-policies", help="List eBay business policy IDs and inventory locations")
    p_pol.add_argument("--marketplace", default="EBAY_US")
    p_pol.add_argument("--create-location", help="Optional merchantLocationKey to create (e.g., HOME_DEFAULT)")
    p_pol.add_argument("--city")
    p_pol.add_argument("--state")
    p_pol.add_argument("--postal-code")
    p_pol.add_argument("--country", default="US")
    p_pol.set_defaults(func=cmd_init_policies)

    p_cat = sub.add_parser("suggest-category", help="Look up eBay categoryId from item title")
    p_cat.add_argument("query", help="Search title / keywords")
    p_cat.add_argument("--tree-id", default="0", help="eBay category tree ID (0 = EBAY_US)")
    p_cat.set_defaults(func=cmd_suggest_category)

    p_post = sub.add_parser("post", help="Upload photos and create/publish an eBay listing")
    p_post.add_argument("--file", default=argparse.SUPPRESS, help="Path to listing JSON file (see listing.example.json)")
    p_post.add_argument("--title", help="Listing title (max 80 chars)")
    p_post.add_argument("--description", help="Listing description text or HTML")
    p_post.add_argument("--price", type=float, help="Fixed price (USD)")
    p_post.add_argument("--condition", help="eBay condition enum (e.g., USED_EXCELLENT, NEW)")
    p_post.add_argument("--category-id", help="eBay categoryId (auto-detected if omitted)")
    p_post.add_argument("--sku", help="Custom SKU (auto-generated if omitted)")
    p_post.add_argument("--quantity", type=int, help="Available quantity (default: 1)")
    p_post.add_argument("--photos", nargs="+", help="Local image file paths or HTTPS URLs")
    p_post.add_argument("--draft-only", action="store_true", help="Create staged offer without publishing live")
    p_post.add_argument("--dry-run", action="store_true", help="Validate & print JSON payloads without calling eBay")
    p_post.add_argument("--validate", action="store_true", default=argparse.SUPPRESS, help="Run offline pre-flight linter and exit")
    p_post.add_argument("--diff-against", default=None, help="Optional baseline JSON file to diff against during --dry-run")
    p_post.add_argument("--cost-basis", type=float, default=argparse.SUPPRESS)
    p_post.add_argument("--shipping-cost", type=float, default=argparse.SUPPRESS)
    p_post.add_argument("--fee-rate", type=float, default=argparse.SUPPRESS)
    p_post.add_argument("--ad-rate-pct", type=float, default=argparse.SUPPRESS)
    p_post.add_argument("--json", dest="json_out", action="store_true", default=argparse.SUPPRESS)
    p_post.set_defaults(func=cmd_post)

    p_list = sub.add_parser("list", help="List active eBay listings with Inventory/Trading API mode")
    p_list.set_defaults(func=cmd_list)

    p_rev = sub.add_parser("revise-price", help="Update live listing price (auto-routes Inventory API vs Trading API)")
    p_rev.add_argument("item_id", help="eBay ItemID")
    p_rev.add_argument("price", type=float, help="New fixed price (USD)")
    p_rev.set_defaults(func=cmd_revise_price)

    p_drop = sub.add_parser("auto-drop", help="Run scheduled percentage price drops from a state JSON file")
    p_drop.add_argument("--state-file", required=True, help="Path to price drop state JSON (see price_drop.example.json)")
    p_drop.add_argument("--apply", action="store_true", help="Apply live price revisions (default: dry-run)")
    p_drop.add_argument("--json", dest="json_out", action="store_true", default=argparse.SUPPRESS)
    p_drop.set_defaults(func=cmd_auto_drop)

    p_arch = sub.add_parser("archive-purchases", help="Download purchased eBay items, specifics, descriptions, and full-res images locally")
    p_arch.add_argument("--out-dir", default="./ebay-purchases", help="Local directory to store archived purchases (default: ./ebay-purchases)")
    p_arch.add_argument("--days", type=int, default=89, help="Recent GetOrders lookback window in days (max 89)")
    p_arch.add_argument("--eml-dir", help="Optional directory of exported eBay purchase .eml receipts to include older orders & CDN image hashes")
    p_arch.add_argument("--workers", type=int, default=8, help="Concurrent GetItem & image download workers (default: 8)")
    p_arch.add_argument("--skip-feedback", action="store_true", help="Skip historical GetFeedback buyer transaction scan")
    p_arch.add_argument("--skip-images", action="store_true", help="Archive metadata/descriptions without downloading images")
    p_arch.set_defaults(func=cmd_archive_purchases)

    p_resell = sub.add_parser("resell", help="Stage or publish a resale listing from an archived purchase item directory")
    p_resell.add_argument("item_dir", help="Path to an archived purchase folder containing metadata.json and images/")
    p_resell.add_argument("--price", type=float, help="Override resale price in USD (defaults to original purchase price)")
    p_resell.add_argument("--condition", help="Override eBay condition enum (defaults to USED_EXCELLENT for prior New items)")
    p_resell.add_argument("--condition-description", help="Optional condition notes for buyers")
    p_resell.add_argument("--title", help="Override listing title (max 80 chars)")
    p_resell.add_argument("--category-id", help="Override eBay categoryId")
    p_resell.add_argument("--sku", help="Custom resale SKU")
    p_resell.add_argument("--quantity", type=int, default=1, help="Available quantity (default: 1)")
    p_resell.add_argument("--draft-only", action="store_true", help="Stage as an editable draft offer in Seller Hub without publishing live")
    p_resell.add_argument("--dry-run", action="store_true", help="Print validated resale payloads without calling eBay")
    p_resell.set_defaults(func=cmd_resell)

    args = parser.parse_args(argv)
    if args.validate and not args.cmd:
        for attr in ("title", "description", "price", "condition", "category_id", "sku", "quantity", "photos"):
            if not hasattr(args, attr):
                setattr(args, attr, None)
        cmd_validate(args)
        return
    if not args.cmd:
        parser.print_help()
        raise SystemExit(2)

    if args.cmd not in ("validate",) and not getattr(args, "validate", False):
        load_dotenv(Path(args.env_file))
    if not args.sandbox and os.getenv("EBAY_ENV", "production").lower() == "sandbox":
        args.sandbox = True
    args.func(args)


if __name__ == "__main__":
    main()

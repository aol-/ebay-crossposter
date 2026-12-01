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
import json
import uuid
import base64
import argparse
import mimetypes
import urllib.parse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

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


def http_json(
    method: str,
    url: str,
    headers: dict,
    body: dict | bytes | None = None,
    timeout: int = 30,
) -> tuple[int, dict, dict]:
    data = None
    req_headers = dict(headers)
    if isinstance(body, dict):
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif isinstance(body, (bytes, bytearray)):
        data = bytes(body)

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return resp.status, dict(resp.headers.items()), parsed
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(raw) if raw.strip() else {"raw": raw}
        except Exception:
            err_json = {"raw": raw}
        raise RuntimeError(f"HTTP {e.code} {method} {url}: {json.dumps(err_json, indent=2)}") from e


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


def build_listing_data(args) -> dict:
    data = {}
    if args.file:
        data = json.loads(Path(args.file).read_text(encoding="utf-8"))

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


def cmd_post(args) -> None:
    item = build_listing_data(args)

    # Validate required fields locally
    missing = [k for k in ("title", "description", "price") if not item.get(k)]
    if missing:
        sys.exit(f"Error: Missing required listing field(s): {', '.join(missing)}")

    title = str(item["title"]).strip()
    if len(title) > 80:
        print(f"[WARN] Title exceeds eBay's 80-char limit ({len(title)} chars); truncating cleanly.")
        title = title[:77].rstrip() + "..."
    item["title"] = title

    cond = str(item["condition"]).upper()
    if cond not in VALID_CONDITIONS:
        sys.exit(f"Error: Invalid condition '{cond}'. Valid values: {sorted(VALID_CONDITIONS)}")

    fulfillment_id = item.get("fulfillment_policy_id") or os.getenv("EBAY_FULFILLMENT_POLICY_ID", "").strip()
    payment_id = item.get("payment_policy_id") or os.getenv("EBAY_PAYMENT_POLICY_ID", "").strip()
    return_id = item.get("return_policy_id") or os.getenv("EBAY_RETURN_POLICY_ID", "").strip()
    location_key = item.get("merchant_location_key") or os.getenv("EBAY_MERCHANT_LOCATION_KEY", "").strip()
    category_id = str(item.get("category_id") or "").strip()

    image_urls = []
    local_photos = []
    for p in item.get("photos", []):
        if str(p).startswith(("http://", "https://")):
            image_urls.append(str(p))
        else:
            local_photos.append(Path(str(p)))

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
    if item.get("aspects"):
        inv_payload["product"]["aspects"] = {
            str(k): (v if isinstance(v, list) else [str(v)])
            for k, v in item["aspects"].items()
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
        print("=== DRY RUN: VALIDATED PAYLOADS (NO API CALLS MADE) ===")
        print("\n[1] Inventory Item Payload (PUT /sell/inventory/v1/inventory_item/" + sku + "):")
        print(json.dumps(inv_payload, indent=2))
        print("\n[2] Offer Payload (POST /sell/inventory/v1/offer):")
        print(json.dumps(offer_payload, indent=2))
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


def trading_api_call(call_name: str, xml_body: str, token: str, sandbox: bool = False) -> ET.Element:
    ep = endpoints(sandbox)
    url = "https://api.sandbox.ebay.com/ws/api.dll" if sandbox else f"{ep['api']}/ws/api.dll"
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
    with urllib.request.urlopen(req, timeout=25) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return ET.fromstring(raw)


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
    state_path = Path(args.state_file)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    pct = float(state.get("drop_pct", 0.05))
    round_whole = bool(state.get("round_to_whole_dollar", False))
    token = None if not args.apply else refresh_access_token(args.sandbox)

    changed = False
    for it in state.get("items", []):
        if not it.get("active", True):
            continue
        cur = float(it["current_price"])
        floor_px = float(it.get("min_floor_price", 1.0))
        raw_next = cur * (1.0 - pct)
        nxt = float(round(raw_next)) if round_whole else round(raw_next, 2)
        nxt = max(floor_px, nxt)
        if nxt >= cur:
            print(f"[SKIP] {it.get('ebay_id')} ({it.get('name')}): at floor ${cur:.2f}")
            continue
        if not args.apply:
            print(f"[DRY-RUN] {it.get('ebay_id')} ({it.get('name')}): ${cur:.2f} -> ${nxt:.2f}")
            continue
        mode = revise_listing_price(token, str(it["ebay_id"]), nxt, sandbox=args.sandbox)
        it["current_price"] = nxt
        changed = True
        print(f"[DROPPED] {it.get('ebay_id')} ({it.get('name')}): ${cur:.2f} -> ${nxt:.2f} ({mode})")

    if args.apply and changed:
        state["last_drop_date"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Cross-post listings to eBay via official Sell Inventory + Media REST APIs")
    parser.add_argument("--env-file", default=".env", help="Path to .env file (default: .env)")
    parser.add_argument("--sandbox", action="store_true", help="Use eBay Sandbox endpoints instead of Production")

    sub = parser.add_subparsers(dest="cmd", required=True)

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
    p_post.add_argument("--file", help="Path to listing JSON file (see listing.example.json)")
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
    p_drop.set_defaults(func=cmd_auto_drop)

    args = parser.parse_args()
    load_dotenv(Path(args.env_file))
    if not args.sandbox and os.getenv("EBAY_ENV", "production").lower() == "sandbox":
        args.sandbox = True
    args.func(args)


if __name__ == "__main__":
    main()

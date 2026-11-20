# eBay Cross-Poster CLI

Zero-dependency Python 3 CLI for cross-posting listings (such as Facebook Marketplace items) directly to your eBay seller account using eBay's official **Sell Inventory**, **Commerce Media**, **Sell Account**, and **Commerce Taxonomy** REST APIs.

## One-Time Setup (5 Minutes)

1. **Create an eBay Developer App:**
   - Sign in at [developer.ebay.com/my/keys](https://developer.ebay.com/my/keys) and create a **Production** keyset (`App ID / Client ID` + `Cert ID / Client Secret`).
   - Under **User Tokens → Get a Token from eBay via Your Application**, create a Redirect URL (`RuName`).
   - Make sure **Business Policies** are enabled on your eBay seller account (Seller Hub → Business Policies).
2. **Configure `.env`:**
   ```bash
   cp .env.example .env
   # Add EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, and EBAY_RU_NAME
   ```
3. **Authorize Your Seller Account (OAuth2):**
   ```bash
   python3 ebay_crosspost.py auth-url
   # Open the printed URL, approve access, copy the `code=` parameter from the redirect URL:
   python3 ebay_crosspost.py exchange-code "<PASTE_CODE_HERE>"
   # Paste the printed EBAY_REFRESH_TOKEN into .env
   ```
4. **Discover Your Business Policy IDs & Location:**
   ```bash
   python3 ebay_crosspost.py init-policies
   # If you don't have an inventory location yet:
   python3 ebay_crosspost.py init-policies --create-location HOME_DEFAULT --city "New York" --state NY --postal-code 10001
   # Add EBAY_FULFILLMENT_POLICY_ID, EBAY_PAYMENT_POLICY_ID, EBAY_RETURN_POLICY_ID, and EBAY_MERCHANT_LOCATION_KEY to .env
   ```

## Cross-Posting a Listing

```bash
# 1. Validate locally (no API calls):
python3 ebay_crosspost.py post --file listing.example.json --dry-run

# 2. Stage as a draft offer in Seller Hub (uploads local photos via Media API):
python3 ebay_crosspost.py post --file my_item.json --draft-only

# 3. Publish live immediately:
python3 ebay_crosspost.py post --file my_item.json
```

## License

GPL-3.0-or-later

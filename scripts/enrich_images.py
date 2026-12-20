import os
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()
ROOM_CODE = os.environ.get("REGALIO_ROOM_ID", "regalio-rodina").strip()

OFF_SEARCH_URL = "https://world.openfoodfacts.org/cgi/search.pl"
MAX_ITEMS_PER_RUN = 60
REQUEST_PAUSE_SECONDS = 0.8
REQUEST_TIMEOUT_SECONDS = 10
CHECKED_AGAIN_AFTER = timedelta(days=14)


def supabase_headers() -> dict:
    if not SUPABASE_URL or not SUPABASE_URL.startswith(("http://", "https://")):
        raise RuntimeError("SUPABASE_URL chybí nebo není platná.")
    if not SUPABASE_KEY:
        raise RuntimeError("SUPABASE_KEY chybí.")
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }


def load_room_row(headers: dict) -> dict | None:
    response = requests.get(
        f"{SUPABASE_URL}/rest/v1/regalio_rooms",
        params={
            "room_code": f"eq.{ROOM_CODE}",
            "select": "room_code,payload,updated_at",
        },
        headers=headers,
        timeout=20,
    )
    response.raise_for_status()
    rows = response.json()
    return rows[0] if rows else None


def save_room_payload(headers: dict, payload: dict, now_iso: str):
    response = requests.post(
        f"{SUPABASE_URL}/rest/v1/regalio_rooms",
        params={"on_conflict": "room_code"},
        headers={**headers, "Prefer": "resolution=merge-duplicates,return=minimal"},
        json={
            "room_code": ROOM_CODE,
            "payload": payload,
            "updated_at": now_iso,
        },
        timeout=25,
    )
    response.raise_for_status()


def parse_iso_datetime(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def is_due_for_check(offer: dict, now_dt: datetime) -> bool:
    image_url = str(offer.get("image_url") or "").strip()
    if image_url.startswith("http"):
        return False

    checked_at = parse_iso_datetime(offer.get("image_checked_at"))
    if checked_at and now_dt - checked_at <= CHECKED_AGAIN_AFTER:
        return False

    category = str(offer.get("category") or "").strip().lower()
    brand = str(offer.get("brand") or "").strip()
    if not brand and category in {"ovoce-zelenina", "pečivo"}:
        return False
    return True


def normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value.casefold())
    return "".join(char for char in normalized if not unicodedata.combining(char))


def matching_words(offer: dict, product: dict) -> bool:
    offer_text = f"{offer.get('name') or ''} {offer.get('brand') or ''}"
    product_text = f"{product.get('product_name') or ''} {product.get('brands') or ''}"
    offer_words = {
        word for word in re.findall(r"[a-z0-9]+", normalize_text(offer_text)) if len(word) > 2
    }
    product_words = {
        word for word in re.findall(r"[a-z0-9]+", normalize_text(product_text)) if len(word) > 2
    }
    minimum_matches = min(2, len(offer_words))
    return minimum_matches > 0 and len(offer_words & product_words) >= minimum_matches


def valid_image_url(product: dict) -> str | None:
    for candidate in (
        product.get("image_front_small_url"),
        product.get("image_small_url"),
    ):
        if not isinstance(candidate, str):
            continue
        parsed = urlparse(candidate.strip())
        if parsed.scheme == "https" and parsed.netloc:
            return candidate.strip()
    return None


def find_product_image(offer: dict, headers: dict) -> str | None:
    search_terms = " ".join(
        part for part in (str(offer.get("name") or "").strip(), str(offer.get("brand") or "").strip()) if part
    )
    response = requests.get(
        OFF_SEARCH_URL,
        params={
            "search_terms": search_terms,
            "search_simple": 1,
            "action": "process",
            "json": 1,
            "page_size": 5,
            "fields": "product_name,brands,image_front_small_url,image_small_url,image_url",
        },
        headers=headers,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    data = response.json()
    products = data.get("products") if isinstance(data, dict) else None
    if not isinstance(products, list):
        return None

    for product in products:
        if not isinstance(product, dict) or not matching_words(offer, product):
            continue
        image_url = valid_image_url(product)
        if image_url:
            return image_url
    return None


def main():
    headers = supabase_headers()
    room_row = load_room_row(headers)
    if not room_row:
        print(f"Supabase místnost '{ROOM_CODE}' nebyla nalezena; nic nebylo změněno.")
        return

    payload = room_row.get("payload")
    if not isinstance(payload, dict):
        raise ValueError(f"Payload místnosti '{ROOM_CODE}' nemá očekávaný formát objektu.")
    offers = payload.get("offers")
    if not isinstance(offers, list):
        print("Payload neobsahuje seznam offers; nic nebylo změněno.")
        return

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    selected = [
        offer for offer in offers
        if isinstance(offer, dict) and is_due_for_check(offer, now_dt)
    ][:MAX_ITEMS_PER_RUN]
    off_headers = {"User-Agent": "RegalioApp/1.0"}
    checked_count = 0
    enriched_count = 0

    for offer in selected:
        if checked_count:
            time.sleep(REQUEST_PAUSE_SECONDS)
        try:
            image_url = find_product_image(offer, off_headers)
            if image_url:
                offer["image_url"] = image_url
                offer["image_source"] = "openfoodfacts"
                enriched_count += 1
        except (requests.RequestException, ValueError) as exc:
            print(f"Open Food Facts chyba pro '{offer.get('name', 'neznámý produkt')}': {exc}")
        finally:
            offer["image_checked_at"] = now_iso
            checked_count += 1

    save_room_payload(headers, payload, now_iso)
    print(f"Zkontrolováno položek: {checked_count}; doplněno fotek: {enriched_count}.")


if __name__ == "__main__":
    main()

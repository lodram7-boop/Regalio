import base64
import hashlib
import io
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "data" / "flyer_sources.json"
STATE_FILE = ROOT / "data" / "flyer_state.json"
FALLBACK_OFFERS_FILE = ROOT / "data" / "fallback_offers.json"
PLACEHOLDER_DIR = ROOT / "assets" / "placeholders"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()
ROOM_CODE = os.environ.get("REGALIO_ROOM_ID", "regalio-rodina").strip()

PRIMARY_GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
BACKUP_GEMINI_MODEL = os.environ.get("GEMINI_BACKUP_MODEL", "gemini-4-hydrogen").strip()

MAX_STORES_PER_RUN = 1
MAX_OFFERS_PER_CALL = 50
MAX_FALLBACK_IMAGES_PER_STORE = 1
PAUSE_BETWEEN_CALLS = 5.0
SNIPPET_CHARS = 9000

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "cs-CZ,cs;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.kupi.cz/",
    "Connection": "keep-alive",
}

CATEGORY_PLACEHOLDERS = {
    "mléčné": "mleko.jpg",
    "maso": "maso.jpg",
    "pečivo": "pecivo.jpg",
    "ovoce-zelenina": "ovoce-zelenina.jpg",
    "trvanlivé": "trvanlive.jpg",
    "nápoje": "napoje.jpg",
    "drogerie": "drogerie.jpg",
}


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _post_gemini_model(model_name: str, payload: dict):
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model_name}:generateContent?key={GEMINI_API_KEY}"
    )
    resp = requests.post(url, json=payload, timeout=75)
    if resp.status_code in (404, 429, 500, 502, 503, 504):
        raise requests.HTTPError(
            f"{resp.status_code} Error for url: {url}",
            response=resp,
        )
    resp.raise_for_status()
    data = resp.json()
    candidates = data.get("candidates") or []
    content_parts = (
        ((candidates[0].get("content") or {}).get("parts")) or []
        if candidates
        else []
    )
    return content_parts[0].get("text", "") if content_parts else ""


def call_gemini(parts: list, response_schema: dict | None = None):
    if not GEMINI_API_KEY:
        raise RuntimeError("Chybí GEMINI_API_KEY")

    gen_config = {
        "temperature": 0.1,
        "responseMimeType": "application/json",
    }
    if response_schema:
        gen_config["responseSchema"] = response_schema

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": gen_config,
    }

    models_to_try = [PRIMARY_GEMINI_MODEL]
    if BACKUP_GEMINI_MODEL and BACKUP_GEMINI_MODEL not in models_to_try:
        models_to_try.append(BACKUP_GEMINI_MODEL)

    last_exc = None
    for m_idx, model_name in enumerate(models_to_try):
        if m_idx > 0:
            time.sleep(PAUSE_BETWEEN_CALLS)
        for attempt in range(2):
            try:
                text = _post_gemini_model(model_name, payload)
                if not text.strip():
                    if response_schema and response_schema.get("type") == "ARRAY":
                        return []
                    return {}
                return json.loads(text)
            except Exception as exc:
                last_exc = exc
                if attempt < 1:
                    time.sleep(PAUSE_BETWEEN_CALLS)
                else:
                    break
    raise last_exc


def extract_candidate_images(html: str, base_url: str, limit: int = 5) -> list[str]:
    imgs: list[str] = []
    attr_matches = re.findall(
        r'(?:src|data-src|data-lazy-src|data-original|data-full|data-image)=["\']([^"\']+\.(?:jpg|jpeg|png|webp)[^"\']*)["\']',
        html,
        flags=re.I,
    )
    for raw in attr_matches:
        full = urljoin(base_url, raw.strip())
        low = full.lower()
        if not full.startswith(("http://", "https://")):
            continue
        if any(
            skip in low
            for skip in ("logo", "icon", "sprite", "avatar", ".svg", "favicon", "badge")
        ):
            continue
        if full not in imgs:
            imgs.append(full)
        if len(imgs) >= limit:
            break
    return imgs


def fetch_page_data(url: str) -> tuple[str, str, list[str]]:
    if not url:
        return "", "", []
    last_exc = None
    for attempt in range(2):
        try:
            r = requests.get(url, headers=HEADERS, timeout=25)
            if r.status_code in (403, 429, 500, 502, 503, 504):
                raise requests.HTTPError(
                    f"{r.status_code} for url: {url}",
                    response=r,
                )
            r.raise_for_status()
            html = r.text
            digest = hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest()[:16]
            clean = re.sub(r"<script.*?>.*?</script>|<style.*?>.*?</style>", " ", html, flags=re.S | re.I)
            clean = re.sub(r"<[^>]+>", " ", clean)
            clean = re.sub(r"\s+", " ", clean).strip()
            snippet = clean[1200 : 1200 + SNIPPET_CHARS] if len(clean) > 2500 else clean[:SNIPPET_CHARS]
            imgs = extract_candidate_images(html, url, limit=5)
            return digest, f"URL: {url}\nTEXT: {snippet}", imgs
        except Exception as exc:
            last_exc = exc
            if attempt < 1:
                time.sleep(3)
            else:
                return f"err:{last_exc}", f"URL: {url}\nERR: {last_exc}", []


def evaluate_and_extract_from_text(
    store: str,
    prev_state: dict,
    page_summary: str,
    now_iso: str,
    max_items: int = MAX_OFFERS_PER_CALL,
) -> dict:
    compact_prev = {
        "last_eval": prev_state.get("last_eval"),
    }
    prompt = (
        f"Obchod: {store}. Čas UTC: {now_iso}. Stav: {json.dumps(compact_prev, ensure_ascii=False)}\n"
        f"{page_summary}\n\n"
        "1) Urči new_flyer_detected (bool), estimated_next_flyer_date (YYYY-MM-DD|null) a stručný reason (česky).\n"
        f"2) Vytáhni max {max_items} akčních položek s cenou: name, brand (značka|null), price (číslo Kč), "
        "unit_label (např. '250 g', '1 kg', '1 l', '1 ks'), category ('mléčné','maso','pečivo','ovoce-zelenina','trvanlivé','nápoje','drogerie'), valid_to (YYYY-MM-DD|null)."
    )
    schema = {
        "type": "OBJECT",
        "properties": {
            "new_flyer_detected": {"type": "BOOLEAN"},
            "estimated_next_flyer_date": {"type": "STRING", "nullable": True},
            "reason": {"type": "STRING"},
            "offers": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING"},
                        "brand": {"type": "STRING", "nullable": True},
                        "price": {"type": "NUMBER"},
                        "unit_label": {"type": "STRING"},
                        "category": {"type": "STRING"},
                        "valid_to": {"type": "STRING", "nullable": True},
                    },
                    "required": ["name", "price"],
                },
            },
        },
        "required": ["new_flyer_detected", "reason", "offers"],
    }
    return call_gemini([{"text": prompt}], schema)


def extract_offers_from_image(store: str, image_bytes: bytes, page_index: int) -> list[dict]:
    b64 = base64.b64encode(image_bytes).decode("ascii")
    prompt = (
        f"Záložní obrázek {page_index} akcí pro {store} (v textu nebyly položky). "
        "Vytáhni produkty s cenou: name, brand (značka|null), price (číslo Kč), unit_label, category, valid_to, box_2d [ymin,xmin,ymax,xmax] 0..1000."
    )
    schema = {
        "type": "ARRAY",
        "items": {
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING"},
                "brand": {"type": "STRING", "nullable": True},
                "price": {"type": "NUMBER"},
                "unit_label": {"type": "STRING"},
                "category": {"type": "STRING"},
                "valid_to": {"type": "STRING", "nullable": True},
                "box_2d": {
                    "type": "ARRAY",
                    "items": {"type": "INTEGER"},
                },
            },
            "required": ["name", "price"],
        },
    }
    return call_gemini(
        [
            {"text": prompt},
            {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
        ],
        schema,
    )


def crop_offer_image(img: Image.Image, box_2d: list[int] | None, out_path: Path) -> bool:
    if not box_2d or len(box_2d) != 4:
        return False
    ymin, xmin, ymax, xmax = box_2d
    pad_y = max(8, int((ymax - ymin) * 0.04))
    pad_x = max(8, int((xmax - xmin) * 0.04))
    w, h = img.size
    left = max(0, int(((xmin - pad_x) / 1000.0) * w))
    top = max(0, int(((ymin - pad_y) / 1000.0) * h))
    right = min(w, int(((xmax + pad_x) / 1000.0) * w))
    bottom = min(h, int(((ymax + pad_y) / 1000.0) * h))
    if right - left < 30 or bottom - top < 30:
        return False
    crop = img.crop((left, top, right, bottom)).convert("RGB")
    crop.thumbnail((640, 640))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    crop.save(out_path, format="JPEG", quality=84, optimize=True)
    return True


def resolve_illustration_url(category: str) -> str | None:
    filename = CATEGORY_PLACEHOLDERS.get((category or "").strip().lower(), "trvanlive.jpg")
    candidate_path = PLACEHOLDER_DIR / filename
    if candidate_path.exists():
        return f"./assets/placeholders/{filename}"
    default_path = PLACEHOLDER_DIR / "default.jpg"
    if default_path.exists():
        return "./assets/placeholders/default.jpg"
    return None


def build_offer_id(store: str, name: str, unit_label: str) -> str:
    key_raw = f"{store.lower().strip()}|{name.lower().strip()}|{unit_label.lower().strip()}"
    digest = hashlib.sha1(key_raw.encode("utf-8")).hexdigest()[:8]
    slug = re.sub(r"[^a-z0-9]+", "-", f"{store}-{name}".lower()).strip("-")[:36]
    return f"auto-{slug}-{digest}"


def upsert_offer(existing_offers: list[dict], offer_obj: dict) -> list[dict]:
    filtered = [o for o in existing_offers if o.get("id") != offer_obj["id"]]
    filtered.append(offer_obj)
    return filtered


def apply_third_level_fallback(
    store: str,
    existing_offers: list[dict],
    fallback_catalog: dict,
    now_iso: str,
) -> tuple[list[dict], int, str]:
    store_items = fallback_catalog.get(store)
    if not isinstance(store_items, list) or not store_items:
        return existing_offers, 0, "3. záložní úroveň: ponechána stávající data"

    count = 0
    for item in store_items[:MAX_OFFERS_PER_CALL]:
        name = (item.get("name") or "").strip()
        try:
            price = float(item.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        if not name or price <= 0:
            continue
        brand = (item.get("brand") or "").strip() or None
        unit_label = (item.get("unit_label") or "1 ks").strip()
        category = (item.get("category") or "trvanlivé").strip()
        offer_id = build_offer_id(store, name, unit_label)
        offer_obj = {
            "id": offer_id,
            "store": store,
            "name": name,
            "brand": brand,
            "price": price,
            "unit_label": unit_label,
            "category": category,
            "valid_to": item.get("valid_to"),
            "image_url": resolve_illustration_url(category),
            "source": "fallback-json",
            "updated_at": now_iso,
        }
        existing_offers = upsert_offer(existing_offers, offer_obj)
        count += 1

    if count > 0:
        return existing_offers, count, f"3. záložní úroveň: načteno {count} položek"
    return existing_offers, 0, "3. záložní úroveň: ponechána stávající data"


def supabase_ready() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY and SUPABASE_URL.startswith(("http://", "https://")))


def supabase_get_room_row() -> dict | None:
    if not supabase_ready():
        return None
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
    }
    r = requests.get(
        f"{SUPABASE_URL}/rest/v1/regalio_rooms",
        params={"room_code": f"eq.{ROOM_CODE}", "select": "room_code,payload,updated_at"},
        headers=headers,
        timeout=20,
    )
    r.raise_for_status()
    rows = r.json()
    return rows[0] if rows else None


def supabase_upsert_room_row(room_code: str, payload: dict, updated_at: str):
    if not supabase_ready():
        print("[Supabase] Přeskočen zápis: chybí nebo je neplatné SUPABASE_URL / SUPABASE_KEY")
        return
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    body = {
        "room_code": room_code,
        "payload": payload,
        "updated_at": updated_at,
    }
    r = requests.post(
        f"{SUPABASE_URL}/rest/v1/regalio_rooms",
        params={"on_conflict": "room_code"},
        headers=headers,
        json=body,
        timeout=25,
    )
    r.raise_for_status()


def main():
    now_iso = datetime.now(timezone.utc).isoformat()
    today_day = now_iso[:10]
    sources = load_json(SOURCES_FILE, {"sources": []}).get("sources", [])
    fallback_catalog = load_json(FALLBACK_OFFERS_FILE, {})
    state = load_json(STATE_FILE, {"last_run": None, "stores": {}})

    existing_row = supabase_get_room_row()
    room_payload = (
        existing_row.get("payload")
        if existing_row and isinstance(existing_row.get("payload"), dict)
        else {}
    )
    existing_offers = (
        room_payload.get("offers")
        if isinstance(room_payload.get("offers"), list)
        else []
    )

    run_counter = int(state.get("run_counter", 0))
    state["run_counter"] = run_counter + 1

    if sources:
        start_idx = (run_counter * MAX_STORES_PER_RUN) % len(sources)
        ordered_sources = sources[start_idx:] + sources[:start_idx]
        batch_sources = ordered_sources[:MAX_STORES_PER_RUN]
    else:
        batch_sources = []

    added_or_updated = 0

    for idx_store, src in enumerate(batch_sources):
        if idx_store > 0:
            time.sleep(PAUSE_BETWEEN_CALLS)

        store = src.get("store", "Obchod")
        candidate_urls: list[str] = []
        if src.get("page_url"):
            candidate_urls.append(src["page_url"])
        for fu in src.get("fallback_urls") or []:
            if fu and fu not in candidate_urls:
                candidate_urls.append(fu)

        prev_store_state = state["stores"].get(store, {})
        prev_hash = prev_store_state.get("last_hash")
        last_checked_day = (prev_store_state.get("last_checked") or "")[:10]
        prev_eval = prev_store_state.get("last_eval") or {}

        eval_summary = {
            "new_flyer_detected": False,
            "estimated_next_flyer_date": prev_eval.get("estimated_next_flyer_date"),
            "reason": prev_eval.get("reason") or "Čeká na vyhodnocení",
        }

        chosen_digest = prev_hash
        extracted_count = 0
        succeeded_from_web = False

        for url_idx, url in enumerate(candidate_urls, start=1):
            if url_idx > 1:
                time.sleep(PAUSE_BETWEEN_CALLS)

            digest, summary, cand_imgs = fetch_page_data(url)
            if digest.startswith("err:"):
                print(f"[{store}] Zdroj #{url_idx} ({url}) selhal: {digest[4:]}")
                continue

            chosen_digest = digest
            page_changed = bool(digest) and digest != prev_hash

            if not GEMINI_API_KEY:
                print(f"[{store}] Chybí GEMINI_API_KEY, přeskakuji extrakci.")
                break

            if not (page_changed or last_checked_day != today_day):
                eval_summary["reason"] = f"Zdroj #{url_idx} beze změny"
                print(f"[{store}] {eval_summary['reason']}")
                succeeded_from_web = True
                break

            try:
                res = evaluate_and_extract_from_text(store, prev_store_state, summary, now_iso)
                eval_summary = {
                    "new_flyer_detected": bool(res.get("new_flyer_detected")),
                    "estimated_next_flyer_date": res.get("estimated_next_flyer_date"),
                    "reason": f"[Zdroj #{url_idx}] {res.get('reason') or 'Vyhodnoceno'}",
                }
                raw_offers = res.get("offers") or []
                for item in raw_offers[:MAX_OFFERS_PER_CALL]:
                    name = (item.get("name") or "").strip()
                    try:
                        price = float(item.get("price") or 0)
                    except (TypeError, ValueError):
                        price = 0.0
                    if not name or price <= 0:
                        continue
                    brand = (item.get("brand") or "").strip() or None
                    unit_label = (item.get("unit_label") or "1 ks").strip()
                    category = (item.get("category") or "trvanlivé").strip()
                    offer_id = build_offer_id(store, name, unit_label)
                    offer_obj = {
                        "id": offer_id,
                        "store": store,
                        "name": name,
                        "brand": brand,
                        "price": price,
                        "unit_label": unit_label,
                        "category": category,
                        "valid_to": item.get("valid_to"),
                        "image_url": resolve_illustration_url(category),
                        "source": "gemini-text",
                        "updated_at": now_iso,
                    }
                    existing_offers = upsert_offer(existing_offers, offer_obj)
                    added_or_updated += 1
                    extracted_count += 1

                if extracted_count == 0 and cand_imgs:
                    img_used = 0
                    for img_url in cand_imgs:
                        if img_used >= MAX_FALLBACK_IMAGES_PER_STORE:
                            break
                        try:
                            ir = requests.get(img_url, headers=HEADERS, timeout=25)
                            ir.raise_for_status()
                            pil_img = Image.open(io.BytesIO(ir.content))
                            if pil_img.width < 250 or pil_img.height < 250:
                                continue
                            img_used += 1
                            time.sleep(PAUSE_BETWEEN_CALLS)
                            buf = io.BytesIO()
                            pil_img.convert("RGB").save(buf, format="JPEG", quality=84)
                            img_items = extract_offers_from_image(store, buf.getvalue(), img_used)
                            for item in img_items[:MAX_OFFERS_PER_CALL]:
                                name = (item.get("name") or "").strip()
                                try:
                                    price = float(item.get("price") or 0)
                                except (TypeError, ValueError):
                                    price = 0.0
                                if not name or price <= 0:
                                    continue
                                brand = (item.get("brand") or "").strip() or None
                                unit_label = (item.get("unit_label") or "1 ks").strip()
                                category = (item.get("category") or "trvanlivé").strip()
                                offer_id = build_offer_id(store, name, unit_label)
                                img_rel = f"assets/offers/{offer_id}.jpg"
                                cropped = crop_offer_image(pil_img, item.get("box_2d"), ROOT / img_rel)
                                final_img = f"./{img_rel}" if cropped else resolve_illustration_url(category)
                                offer_obj = {
                                    "id": offer_id,
                                    "store": store,
                                    "name": name,
                                    "brand": brand,
                                    "price": price,
                                    "unit_label": unit_label,
                                    "category": category,
                                    "valid_to": item.get("valid_to"),
                                    "image_url": final_img,
                                    "source": "gemini-image-fallback",
                                    "updated_at": now_iso,
                                }
                                existing_offers = upsert_offer(existing_offers, offer_obj)
                                added_or_updated += 1
                                extracted_count += 1
                        except Exception as iexc:
                            print(f"[{store}] Záložní obrázek selhal: {iexc}")

                print(f"[{store}] {eval_summary['reason']} | položek: {extracted_count}")
                if extracted_count > 0:
                    succeeded_from_web = True
                    break
                else:
                    print(f"[{store}] Zdroj #{url_idx} bez položek, zkouším další zdroj.")
            except Exception as exc:
                eval_summary["reason"] = f"[Zdroj #{url_idx}] Chyba: {exc}"
                print(f"[{store}] {eval_summary['reason']}")

        if not succeeded_from_web:
            existing_offers, fb_count, fb_reason = apply_third_level_fallback(
                store, existing_offers, fallback_catalog, now_iso
            )
            added_or_updated += fb_count
            eval_summary["reason"] = f"{eval_summary['reason']} | {fb_reason}"
            print(f"[{store}] {fb_reason}")

        state["stores"][store] = {
            "last_checked": now_iso,
            "last_hash": chosen_digest,
            "last_eval": eval_summary,
        }

    state["last_run"] = now_iso
    state["last_sync_count"] = added_or_updated
    save_json(STATE_FILE, state)

    room_payload["offers"] = existing_offers
    room_payload["flyer_sync_status"] = {
        "last_run": now_iso,
        "updated_offers": added_or_updated,
        "stores": state["stores"],
    }
    room_payload["updated_at"] = now_iso

    supabase_upsert_room_row(ROOM_CODE, room_payload, now_iso)

    print(
        f"Hotovo. V této dávce: {len(batch_sources)}/{len(sources)}, "
        f"upraveno/přidáno: {added_or_updated} (celkem v nabídce: {len(existing_offers)})"
    )


if __name__ == "__main__":
    main()

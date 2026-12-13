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

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()
ROOM_CODE = os.environ.get("REGALIO_ROOM_ID", "regalio-rodina").strip()

GEMINI_MODEL = "gemini-3.5-flash-lite"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def call_gemini(parts: list, response_schema: dict | None = None):
    if not GEMINI_API_KEY:
        raise RuntimeError("Chybí GEMINI_API_KEY")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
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
    resp = requests.post(url, json=payload, timeout=90)
    resp.raise_for_status()
    data = resp.json()
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(text)


def fetch_page_data(url: str) -> tuple[str, str, list[str]]:
    if not url:
        return "", "", []
    try:
        r = requests.get(url, headers=HEADERS, timeout=25)
        r.raise_for_status()
        html = r.text
        digest = hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest()[:16]
        clean = re.sub(r"<script.*?>.*?</script>|<style.*?>.*?</style>", " ", html, flags=re.S | re.I)
        clean = re.sub(r"<[^>]+>", " ", clean)
        clean = re.sub(r"\s+", " ", clean).strip()[:8000]

        raw_imgs = re.findall(
            r'(?:src|data-src|content)=["\']([^"\']+\.(?:jpg|jpeg|png|webp)[^"\']*)["\']',
            html,
            flags=re.I,
        )
        candidate_imgs = []
        for raw in raw_imgs:
            full = urljoin(url, raw)
            if any(skip in full.lower() for skip in ("logo", "icon", "sprite", "avatar", "svg")):
                continue
            if full not in candidate_imgs:
                candidate_imgs.append(full)
            if len(candidate_imgs) >= 8:
                break

        summary = f"URL: {url}\nTEXT_SNIPPET: {clean}\nCANDIDATE_IMAGES: {candidate_imgs}"
        return digest, summary, candidate_imgs
    except Exception as exc:
        return f"err:{exc}", f"URL: {url}\nFETCH_ERROR: {exc}", []


def evaluate_flyer_status(store: str, prev_state: dict, page_summary: str, now_iso: str) -> dict:
    prompt = (
        f"Jsi analytik akčních letáků pro obchod {store}. Aktuální čas (UTC): {now_iso}.\n"
        f"Předchozí stav: {json.dumps(prev_state, ensure_ascii=False)}\n"
        f"Data ze stránky obchodu: {page_summary}\n\n"
        "Posuď:\n"
        "1) new_flyer_detected: true, pokud se na stránce objevil nový akční leták nebo nové období platnosti oproti předchozímu stavu.\n"
        "2) estimated_next_flyer_date: odhadované datum dalšího nového letáku (YYYY-MM-DD) podle platnosti aktuálního letáku, nebo null.\n"
        "3) selected_flyer_images: vyber z CANDIDATE_IMAGES nejvýše 4 URL obrázků, které nejpravděpodobněji představují stránky nebo náhledy letáku.\n"
        "4) reason: stručné české shrnutí stavu."
    )
    schema = {
        "type": "OBJECT",
        "properties": {
            "new_flyer_detected": {"type": "BOOLEAN"},
            "estimated_next_flyer_date": {"type": "STRING", "nullable": True},
            "selected_flyer_images": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
            },
            "reason": {"type": "STRING"},
        },
        "required": ["new_flyer_detected", "selected_flyer_images", "reason"],
    }
    return call_gemini([{"text": prompt}], schema)


def extract_offers_and_boxes(store: str, image_bytes: bytes, page_index: int) -> list[dict]:
    b64 = base64.b64encode(image_bytes).decode("ascii")
    prompt = (
        f"Toto je obrázek/strana {page_index} akční nabídky obchodu {store}. "
        "Vytáhni všechny zřetelné akční produkty s cenou. "
        "Pro každý produkt vrať:\n"
        "- name: název produktu včetně gramáže/objemu (např. 'Jihočeské máslo 250 g')\n"
        "- price: akční cena jako číslo v Kč\n"
        "- unit_label: velikost balení nebo jednotka (např. '250 g', '1 kg', '1 l', '30 ks')\n"
        "- category: jedna z hodnot 'mléčné', 'maso', 'pečivo', 'ovoce-zelenina', 'trvanlivé', 'nápoje', 'drogerie'\n"
        "- valid_to: datum konce platnosti (YYYY-MM-DD) pokud je na obrázku uvedeno, jinak null\n"
        "- box_2d: [ymin, xmin, ymax, xmax] na stupnici 0..1000 ohraničující samotnou fotku produktu."
    )
    schema = {
        "type": "ARRAY",
        "items": {
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING"},
                "price": {"type": "NUMBER"},
                "unit_label": {"type": "STRING"},
                "category": {"type": "STRING"},
                "valid_to": {"type": "STRING", "nullable": True},
                "box_2d": {
                    "type": "ARRAY",
                    "items": {"type": "INTEGER"},
                },
            },
            "required": ["name", "price", "box_2d"],
        },
    }
    return call_gemini(
        [
            {"text": prompt},
            {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
        ],
        schema,
    )


def crop_offer_image(img: Image.Image, box_2d: list[int], out_path: Path) -> bool:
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


def supabase_ready() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY and SUPABASE_URL.startswith(("http://", "https://")))


def supabase_get_room_row() -> dict | None:
    if not supabase_ready():
        print(
            f"[Supabase] Přeskočeno čtení: SUPABASE_URL_len={len(SUPABASE_URL)}, "
            f"starts_http={SUPABASE_URL.startswith(('http://', 'https://'))}, "
            f"SUPABASE_KEY_len={len(SUPABASE_KEY)}"
        )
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
    if not r.ok:
        print(
            f"[Supabase] GET chyba: status={r.status_code}, "
            f"key_prefix={SUPABASE_KEY[:8]}, key_len={len(SUPABASE_KEY)}, "
            f"body={r.text[:300]}"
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
    if not r.ok:
        print(
            f"[Supabase] POST chyba: status={r.status_code}, "
            f"body={r.text[:300]}"
        )
    r.raise_for_status()


def main():
    now_iso = datetime.now(timezone.utc).isoformat()
    today_day = now_iso[:10]
    sources = load_json(SOURCES_FILE, {"sources": []}).get("sources", [])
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

    added_or_updated = 0

    for src in sources:
        store = src.get("store", "Obchod")
        page_url = src.get("page_url", "")
        prev_store_state = state["stores"].get(store, {})
        prev_hash = prev_store_state.get("last_hash")
        last_checked_day = (prev_store_state.get("last_checked") or "")[:10]

        digest, summary, _ = fetch_page_data(page_url)
        page_changed = bool(digest) and not digest.startswith("err:") and digest != prev_hash

        eval_res = prev_store_state.get("last_eval") or {
            "new_flyer_detected": False,
            "estimated_next_flyer_date": None,
            "selected_flyer_images": [],
            "reason": "Čeká na první vyhodnocení",
        }

        if GEMINI_API_KEY and (page_changed or last_checked_day != today_day):
            try:
                eval_res = evaluate_flyer_status(store, prev_store_state, summary, now_iso)
            except Exception as exc:
                eval_res = {
                    **eval_res,
                    "new_flyer_detected": False,
                    "reason": f"Chyba vyhodnocení: {exc}",
                }
        else:
            eval_res = {
                **eval_res,
                "new_flyer_detected": False,
                "reason": "Stránka beze změny od poslední kontroly",
            }

        manual_imgs = list(src.get("flyer_images") or [])
        auto_imgs = list(eval_res.get("selected_flyer_images") or [])
        target_images = manual_imgs if manual_imgs else auto_imgs

        should_extract = bool(eval_res.get("new_flyer_detected")) or (
            bool(manual_imgs) and page_changed
        )

        if should_extract and target_images and GEMINI_API_KEY:
            for idx, img_url in enumerate(target_images[:4], start=1):
                try:
                    ir = requests.get(img_url, headers=HEADERS, timeout=30)
                    ir.raise_for_status()
                    pil_img = Image.open(io.BytesIO(ir.content))
                    if pil_img.width < 250 or pil_img.height < 250:
                        continue
                    buf = io.BytesIO()
                    pil_img.convert("RGB").save(buf, format="JPEG", quality=88)
                    items = extract_offers_and_boxes(store, buf.getvalue(), idx)
                    for item in items:
                        name = (item.get("name") or "").strip()
                        price = float(item.get("price") or 0)
                        if not name or price <= 0:
                            continue
                        slug = re.sub(r"[^a-z0-9]+", "-", f"{store}-{name}".lower()).strip("-")[:48]
                        offer_id = f"auto-{slug}"
                        img_rel = f"assets/offers/{offer_id}.jpg"
                        cropped = crop_offer_image(pil_img, item.get("box_2d") or [], ROOT / img_rel)
                        offer_obj = {
                            "id": offer_id,
                            "store": store,
                            "name": name,
                            "price": price,
                            "unit_label": item.get("unit_label") or "1 ks",
                            "category": item.get("category") or "trvanlivé",
                            "valid_to": item.get("valid_to"),
                            "image_url": f"./{img_rel}" if cropped else None,
                            "source": "gemini-auto",
                            "updated_at": now_iso,
                        }
                        existing_offers = [o for o in existing_offers if o.get("id") != offer_id]
                        existing_offers.append(offer_obj)
                        added_or_updated += 1
                except Exception as exc:
                    print(f"[{store}] Chyba obrázku {idx}: {exc}")

        state["stores"][store] = {
            "last_checked": now_iso,
            "last_hash": digest,
            "last_eval": eval_res,
        }
        print(f"[{store}] {eval_res.get('reason')}")
        time.sleep(0.5)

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

    print(f"Hotovo. Zkontrolováno obchodů: {len(sources)}, upraveno/přidáno položek: {added_or_updated}")


if __name__ == "__main__":
    main()

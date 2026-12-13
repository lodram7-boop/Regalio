import base64
import hashlib
import io
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "data" / "flyer_sources.json"
STATE_FILE = ROOT / "data" / "flyer_state.json"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()
ROOM_CODE = os.environ.get("REGALIO_ROOM_ID", "regalio-rodina").strip()

GEMINI_MODEL = "gemini-4-hydrogen"
MAX_IMAGES_PER_STORE = 12
MAX_RUNTIME_SECONDS = 240

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "cs-CZ,cs;q=0.9,en;q=0.8",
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
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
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

    last_exc = None
    for attempt in range(3):
        try:
            resp = requests.post(url, json=payload, timeout=90)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(
                    f"{resp.status_code} Server Error for url: {url}",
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
            text = content_parts[0].get("text", "") if content_parts else ""
            if not text.strip():
                if response_schema and response_schema.get("type") == "ARRAY":
                    return []
                return {}
            return json.loads(text)
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(2 ** (attempt + 1))
            else:
                raise last_exc


def _pick_largest_from_srcset(srcset_val: str) -> str | None:
    best_url = None
    best_score = -1
    for part in srcset_val.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        candidate_url = tokens[0].strip()
        score = 0
        if len(tokens) > 1:
            desc = tokens[1].lower()
            if desc.endswith("w"):
                try:
                    score = int(desc[:-1])
                except ValueError:
                    score = 0
            elif desc.endswith("x"):
                try:
                    score = int(float(desc[:-1]) * 1000)
                except ValueError:
                    score = 0
        if score >= best_score:
            best_score = score
            best_url = candidate_url
    return best_url


def extract_images_from_html(html: str, base_url: str, limit: int = 40) -> list[str]:
    imgs: list[str] = []

    def _add(raw_url: str | None):
        if not raw_url or len(imgs) >= limit:
            return
        full = urljoin(base_url, raw_url.strip())
        low = full.lower()
        if not full.startswith(("http://", "https://")):
            return
        if any(
            skip in low
            for skip in ("logo", "icon", "sprite", "avatar", ".svg", "favicon", "badge")
        ):
            return
        if full not in imgs:
            imgs.append(full)

    attr_matches = re.findall(
        r'(?:src|data-src|data-lazy-src|data-original|data-full|data-image|content)=["\']([^"\']+\.(?:jpg|jpeg|png|webp)[^"\']*)["\']',
        html,
        flags=re.I,
    )
    for raw in attr_matches:
        _add(raw)

    srcset_matches = re.findall(
        r'(?:srcset|data-srcset)=["\']([^"\']+)["\']',
        html,
        flags=re.I,
    )
    for srcset in srcset_matches:
        picked = _pick_largest_from_srcset(srcset)
        if picked and re.search(r"\.(?:jpg|jpeg|png|webp)(?:\?|$|#)", picked, flags=re.I):
            _add(picked)

    return imgs[:limit]


def extract_flyer_links_from_html(html: str, base_url: str, limit: int = 6) -> list[str]:
    base_host = urlparse(base_url).netloc.lower()
    hrefs = re.findall(r'href=["\']([^"\']+)["\']', html, flags=re.I)
    links: list[str] = []
    for href in hrefs:
        if href.startswith("#") or href.startswith("javascript:") or href.startswith("mailto:"):
            continue
        full = urljoin(base_url, href)
        parsed = urlparse(full)
        if parsed.scheme not in ("http", "https"):
            continue
        if base_host and base_host not in parsed.netloc.lower():
            continue
        path_low = parsed.path.lower()
        if any(
            k in path_low
            for k in ("letak", "katalog", "akcni", "nabidka", "brozura", "flyer", "strana", "page")
        ):
            if full.rstrip("/") != base_url.rstrip("/") and full not in links:
                links.append(full)
        if len(links) >= limit:
            break
    return links


def fetch_page_data(url: str) -> tuple[str, str, list[str], list[str]]:
    if not url:
        return "", "", [], []
    try:
        r = requests.get(url, headers=HEADERS, timeout=25)
        r.raise_for_status()
        html = r.text
        digest = hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest()[:16]
        clean = re.sub(r"<script.*?>.*?</script>|<style.*?>.*?</style>", " ", html, flags=re.S | re.I)
        clean = re.sub(r"<[^>]+>", " ", clean)
        clean = re.sub(r"\s+", " ", clean).strip()[:8000]

        candidate_imgs = extract_images_from_html(html, url, limit=40)
        flyer_links = extract_flyer_links_from_html(html, url, limit=6)

        summary = (
            f"URL: {url}\n"
            f"TEXT_SNIPPET: {clean}\n"
            f"FLYER_LINKS: {flyer_links}\n"
            f"CANDIDATE_IMAGES: {candidate_imgs[:20]}"
        )
        return digest, summary, candidate_imgs, flyer_links
    except Exception as exc:
        return f"err:{exc}", f"URL: {url}\nFETCH_ERROR: {exc}", [], []


def collect_images_from_flyer_links(flyer_links: list[str], fallback_imgs: list[str]) -> list[str]:
    collected: list[str] = []
    for link in flyer_links[:5]:
        try:
            r = requests.get(link, headers=HEADERS, timeout=25)
            r.raise_for_status()
            imgs = extract_images_from_html(r.text, link, limit=25)
            for img in imgs:
                if img not in collected:
                    collected.append(img)
                if len(collected) >= 30:
                    return collected
        except Exception as exc:
            print(f"  [Detail letáku] Nelze načíst {link}: {exc}")
    for img in fallback_imgs:
        if img not in collected:
            collected.append(img)
        if len(collected) >= 30:
            break
    return collected


def evaluate_flyer_status(store: str, prev_state: dict, page_summary: str, now_iso: str) -> dict:
    prompt = (
        f"Jsi analytik akčních letáků pro obchod {store}. Aktuální čas (UTC): {now_iso}.\n"
        f"Předchozí stav: {json.dumps(prev_state, ensure_ascii=False)}\n"
        f"Data ze stránky obchodu: {page_summary}\n\n"
        "Posuď:\n"
        "1) new_flyer_detected: true, pokud se na stránce objevil nový akční leták nebo nové období platnosti oproti předchozímu stavu.\n"
        "2) estimated_next_flyer_date: odhadované datum dalšího nového letáku (YYYY-MM-DD) podle platnosti aktuálního letáku, nebo null.\n"
        f"3) selected_flyer_images: vyber z dostupných obrázků nejvýše {MAX_IMAGES_PER_STORE} URL obrázků, "
        "které nejpravděpodobněji představují stránky samotného letáku (upřednostni větší obrázky stránek letáku před malými obálkami).\n"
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


def build_offer_id(store: str, name: str, unit_label: str) -> str:
    key_raw = f"{store.lower().strip()}|{name.lower().strip()}|{unit_label.lower().strip()}"
    digest = hashlib.sha1(key_raw.encode("utf-8")).hexdigest()[:8]
    slug = re.sub(r"[^a-z0-9]+", "-", f"{store}-{name}".lower()).strip("-")[:36]
    return f"auto-{slug}-{digest}"


def main():
    started_at = time.monotonic()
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
        if time.monotonic() - started_at > MAX_RUNTIME_SECONDS:
            print("[Stop] Dosažen bezpečný časový limit běhu, ukládám průběžný stav.")
            break

        store = src.get("store", "Obchod")
        page_url = src.get("page_url", "")
        prev_store_state = state["stores"].get(store, {})
        prev_hash = prev_store_state.get("last_hash")
        last_checked_day = (prev_store_state.get("last_checked") or "")[:10]

        digest, summary, page_imgs, flyer_links = fetch_page_data(page_url)
        detail_imgs = collect_images_from_flyer_links(flyer_links, page_imgs)
        enriched_summary = f"{summary}\nDETAIL_FLYER_IMAGES: {detail_imgs[:25]}"

        page_changed = bool(digest) and not digest.startswith("err:") and digest != prev_hash

        eval_res = prev_store_state.get("last_eval") or {
            "new_flyer_detected": False,
            "estimated_next_flyer_date": None,
            "selected_flyer_images": [],
            "reason": "Čeká na první vyhodnocení",
        }

        if GEMINI_API_KEY and (page_changed or last_checked_day != today_day):
            try:
                eval_res = evaluate_flyer_status(store, prev_store_state, enriched_summary, now_iso)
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
        gemini_imgs = list(eval_res.get("selected_flyer_images") or [])
        merged_auto: list[str] = []
        for u in gemini_imgs + detail_imgs:
            if u not in merged_auto:
                merged_auto.append(u)
            if len(merged_auto) >= MAX_IMAGES_PER_STORE:
                break

        target_images = manual_imgs if manual_imgs else merged_auto

        print(
            f"[{store}] odkazů na letáky: {len(flyer_links)}, "
            f"kandidátů obrázků: {len(detail_imgs)}, vybráno: {len(target_images)}"
        )

        should_extract = bool(eval_res.get("new_flyer_detected")) or (
            bool(manual_imgs) and page_changed
        )

        if should_extract and target_images and GEMINI_API_KEY:
            for idx, img_url in enumerate(target_images[:MAX_IMAGES_PER_STORE], start=1):
                if time.monotonic() - started_at > MAX_RUNTIME_SECONDS:
                    print(f"[{store}] Časový limit dosažen u obrázku {idx}.")
                    break
                try:
                    ir = requests.get(img_url, headers=HEADERS, timeout=30)
                    ir.raise_for_status()
                    pil_img = Image.open(io.BytesIO(ir.content))
                    if pil_img.width < 250 or pil_img.height < 250:
                        print(f"[{store}] obrázek {idx} přeskočen (malý rozměr {pil_img.size})")
                        continue
                    buf = io.BytesIO()
                    pil_img.convert("RGB").save(buf, format="JPEG", quality=88)
                    items = extract_offers_and_boxes(store, buf.getvalue(), idx)
                    print(f"[{store}] obrázek {idx} ({pil_img.size}): extrahováno položek={len(items)}")
                    for item in items:
                        name = (item.get("name") or "").strip()
                        price = float(item.get("price") or 0)
                        if not name or price <= 0:
                            continue
                        unit_label = (item.get("unit_label") or "1 ks").strip()
                        offer_id = build_offer_id(store, name, unit_label)
                        img_rel = f"assets/offers/{offer_id}.jpg"
                        cropped = crop_offer_image(pil_img, item.get("box_2d") or [], ROOT / img_rel)
                        offer_obj = {
                            "id": offer_id,
                            "store": store,
                            "name": name,
                            "price": price,
                            "unit_label": unit_label,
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

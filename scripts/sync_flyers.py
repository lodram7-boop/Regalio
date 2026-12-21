import base64
import hashlib
import io
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import requests
from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "data" / "flyer_sources.json"
STATE_FILE = ROOT / "data" / "flyer_state.json"
PLACEHOLDER_DIR = ROOT / "assets" / "placeholders"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()
ROOM_CODE = os.environ.get("REGALIO_ROOM_ID", "regalio-rodina").strip()

PRIMARY_GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
BACKUP_GEMINI_MODEL = os.environ.get("GEMINI_BACKUP_MODEL", "gemini-4-hydrogen").strip()

MAX_STORES_PER_RUN = 1
MAX_PAGES_PER_FLYER_RUN = 18
MAX_DETAILS_PER_PAGE = 8
MAX_OFFERS_PER_PAGE = 35
MAX_RUN_SECONDS = 300
MAX_CONSECUTIVE_FAILURES = 3
MAX_API_RETRIES = 2
COMPLETED_COOLDOWN_HOURS = 20
PAUSE_BETWEEN_CALLS = 1.2
PAGE_TEXT_CHARS = 9000
DETAIL_TEXT_CHARS = 4500
MAX_IMAGE_WIDTH = 850
IMAGE_JPEG_QUALITY = 72
GEMINI_TIMEOUT = 55

CATEGORY_PLACEHOLDERS = {
    "mléčné": "mleko.jpg",
    "maso": "maso.jpg",
    "pečivo": "pecivo.jpg",
    "ovoce-zelenina": "ovoce-zelenina.jpg",
    "trvanlivé": "trvanlive.jpg",
    "nápoje": "napoje.jpg",
    "drogerie": "drogerie.jpg",
}

KEYWORD_PLACEHOLDERS = [
    (("máslo", "maslo", "rama", "flora", "perla"), "maslo.jpg"),
    (("mléko", "mleko", "kefír", "podmáslí"), "mleko.jpg"),
    (("jogurt", "actimel", "activia", "pribináček", "lipánek", "pudink"), "jogurt.jpg"),
    (("sýr", "syr", "eidam", "gouda", "ementál", "hermelín", "camembert", "mozzarella", "niva", "parmazán", "lučina", "žervé"), "syr.jpg"),
    (("tvaroh", "smetana", "šlehačka", "zakysaná", "mascarpone"), "tvaroh.jpg"),
    (("vejce", "vajíčka"), "vejce.jpg"),
    (("kuřecí", "kuře", "krůtí", "prsní", "stehna", "křídla"), "kureci.jpg"),
    (("vepřov", "krkovice", "pečeně", "kotleta", "bůček", "panenka", "plec", "kýta"), "veprove.jpg"),
    (("hověz", "mleté maso", "steak", "svíčková"), "hovezi.jpg"),
    (("šunka", "salám", "párek", "párky", "klobása", "slanina", "paštika", "vysočina"), "uzeniny.jpg"),
    (("losos", "tuňák", "treska", "ryb", "filé", "makrela", "krevety"), "ryby.jpg"),
    (("chléb", "chleba", "toustový", "toast"), "chleb.jpg"),
    (("rohlík", "houska", "bageta", "kaiserka", "bulka", "croissant", "kobliha", "koláč"), "pecivo.jpg"),
    (("jablk", "banán", "pomeranč", "mandarink", "citron", "hrozny", "jahod", "borůvk", "hrušk", "meloun", "kiwi", "mango", "avokád"), "ovoce.jpg"),
    (("rajč", "okurk", "paprik", "brambor", "mrkev", "cibul", "česnek", "salát", "zelí", "brokolic", "květák", "cuketa"), "zelenina.jpg"),
    (("káva", "kava", "espresso", "nescafé", "jacobs", "tchibo", "lavazza", "kapsle"), "kava.jpg"),
    (("čaj", "caj"), "caj.jpg"),
    (("pivo", "kozel", "pilsner", "plzeň", "gambrinus", "radegast", "budvar", "staropramen", "birell", "ležík", "ležák"), "pivo.jpg"),
    (("víno", "vino", "prosecco", "sekt", "bohemia", "rum", "vodka", "whisky", "becherovka", "fernet"), "vino.jpg"),
    (("cola", "kofola", "pepsi", "fanta", "sprite", "džus", "sirup", "mattoni", "magnesia", "voda", "minerál", "energy", "red bull"), "nealko.jpg"),
    (("čokolád", "milka", "lindt", "studentská", "sušenk", "oplatk", "bonbon", "haribo", "horalky", "tatranky", "nutella"), "sladkosti.jpg"),
    (("chips", "brambůrk", "bohemia", "lays", "ořech", "arašíd", "tyčinky", "krekry"), "slane.jpg"),
    (("těstovin", "špaget", "rýže", "mouka", "cukr", "kuskus", "luštěnin", "čočka", "fazole"), "testoviny.jpg"),
    (("olej", "olivový", "slunečnicový", "řepkový", "ocet", "kečup", "hořčice", "majonéza", "tatarská"), "olej.jpg"),
    (("pizza", "zmrzlin", "nanuk", "hranolky", "mražen"), "mrazene.jpg"),
    (("prací", "aviváž", "ariel", "persil", "lenor", "savo", "jar", "tablety do myčky", "myčk"), "prani.jpg"),
    (("toaletní", "papír", "ubrousky", "šampon", "sprchový", "mýdlo", "zubní", "pasta", "deodorant", "plenk"), "hygiena.jpg"),
    (("kočk", "pes", "psí", "granule", "kapsičk", "whiskas", "felix", "pedigree", "friskies"), "mazlicci.jpg"),
]

FLYER_CONTAINER_SELECTORS = [
    ".page__wrapper",
    ".sheet__list",
    "[class*='product-listing' i]",
    "[class*='flyer-viewer' i]",
    "[class*='leaflet-viewer' i]",
    "[class*='brochure-viewer' i]",
    "main",
]


class QuotaExceededError(RuntimeError):
    pass


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_iso_dt(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def is_store_in_cooldown(store_state: dict, now_dt: datetime) -> tuple[bool, float]:
    if not isinstance(store_state, dict):
        return False, 0.0
    if store_state.get("active_flyer"):
        return False, 0.0
    last_done = parse_iso_dt(store_state.get("last_completed_at"))
    if not last_done:
        return False, 0.0
    elapsed_hours = (now_dt - last_done).total_seconds() / 3600.0
    if elapsed_hours < COMPLETED_COOLDOWN_HOURS:
        return True, max(0.0, COMPLETED_COOLDOWN_HOURS - elapsed_hours)
    return False, 0.0


def compress_image_to_jpeg(raw_bytes: bytes) -> bytes:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = img.convert("RGB")
        if rgb.width > MAX_IMAGE_WIDTH:
            ratio = MAX_IMAGE_WIDTH / float(rgb.width)
            new_h = max(1, int(rgb.height * ratio))
            rgb = rgb.resize((MAX_IMAGE_WIDTH, new_h), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        rgb.save(out, format="JPEG", quality=IMAGE_JPEG_QUALITY, optimize=True)
        return out.getvalue()


def _post_gemini_model(model_name: str, payload: dict):
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model_name}:generateContent?key={GEMINI_API_KEY}"
    )
    last_err = None
    for attempt in range(MAX_API_RETRIES + 1):
        try:
            resp = requests.post(url, json=payload, timeout=GEMINI_TIMEOUT)
            if resp.status_code == 429:
                raise QuotaExceededError(f"429 TooManyRequests for model {model_name}")
            if resp.status_code in (500, 502, 503, 504):
                last_err = requests.HTTPError(
                    f"{resp.status_code} Error for url: {url}",
                    response=resp,
                )
                if attempt < MAX_API_RETRIES:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise last_err
            if resp.status_code == 404:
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
        except requests.exceptions.Timeout as tex:
            last_err = tex
            if attempt < MAX_API_RETRIES:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    if last_err:
        raise last_err
    return ""


def call_gemini(parts: list, response_schema: dict | None = None, allow_backup: bool = True, phase: str = ""):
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
    if allow_backup and BACKUP_GEMINI_MODEL and BACKUP_GEMINI_MODEL not in models_to_try:
        models_to_try.append(BACKUP_GEMINI_MODEL)

    last_exc = None
    for m_idx, model_name in enumerate(models_to_try):
        if m_idx > 0:
            time.sleep(PAUSE_BETWEEN_CALLS)
        try:
            text = _post_gemini_model(model_name, payload)
            if not text.strip():
                if response_schema and response_schema.get("type") == "ARRAY":
                    return []
                return {}
            return json.loads(text)
        except QuotaExceededError:
            raise
        except Exception as exc:
            last_exc = RuntimeError(f"[{phase or 'gemini'}/{model_name}] {exc}")
            continue
    raise last_exc


def pick_new_flyer(store: str, overview_text: str, links: list[dict], store_state: dict, now_iso: str) -> dict:
    completed = store_state.get("completed_flyers") or []
    active = store_state.get("active_flyer")
    prompt = (
        f"Obchod: {store}. Čas UTC: {now_iso}.\n"
        f"Již dokončené zdroje/letáky: {json.dumps(completed, ensure_ascii=False)}\n"
        f"Rozpracovaný zdroj/leták: {json.dumps(active, ensure_ascii=False)}\n"
        f"Nalezené odkazy na stránce: {json.dumps(links[:30], ensure_ascii=False)}\n"
        f"Text stránky:\n{overview_text[:5000]}\n\n"
        "Vyhodnoť, zda je k dispozici nový nebo rozpracovaný katalog/leták pro tento obchod, který ještě není dokončen.\n"
        "Pokud je na stránce seznam akčních produktů nebo aktuální leták obchodu (např. na Letáko.cz nebo webu obchodu), vrať has_new_flyer=true.\n"
        "Vrať objekt:\n"
        "- has_new_flyer (bool): true pokud je nový nebo rozpracovaný leták/katalog k procházení\n"
        "- flyer_title (string|null): název a období platnosti letáku nebo katalogu\n"
        "- flyer_url (string|null): nejpřesnější URL z nalezených odkazů (nebo null, pokud už jsme přímo na správné stránce)\n"
        "- link_text (string|null): text/popis karty nebo odkazu na stránce pro kliknutí\n"
        "- estimated_next_flyer_date (string|null): YYYY-MM-DD nebo null\n"
        "- reason (string): stručné české shrnutí"
    )
    schema = {
        "type": "OBJECT",
        "properties": {
            "has_new_flyer": {"type": "BOOLEAN"},
            "flyer_title": {"type": "STRING", "nullable": True},
            "flyer_url": {"type": "STRING", "nullable": True},
            "link_text": {"type": "STRING", "nullable": True},
            "estimated_next_flyer_date": {"type": "STRING", "nullable": True},
            "reason": {"type": "STRING"},
        },
        "required": ["has_new_flyer", "reason"],
    }
    return call_gemini([{"text": prompt}], schema, allow_backup=True, phase="pick_new_flyer")


def extract_detail_offer_from_text(
    store: str, page_no: int, idx: int, detail_text: str, today_str: str
) -> dict | None:
    prompt = (
        f"Obchod: {store}, strana katalogu {page_no}, detail položky #{idx}.\n"
        f"Dnešní datum je {today_str}. Pokud je u platnosti jen den a měsíc (např. 20. 12. nebo 31. 1.), doplň správný rok vzhledem k dnešnímu datu.\n"
        f"Text stránky detailu produktu:\n{detail_text[:DETAIL_TEXT_CHARS]}\n\n"
        f"Vytáhni akční položku s cenou pro obchod {store} (pokud není k dispozici, vrať null):\n"
        "- name: přesný název produktu\n"
        "- brand: značka produktu nebo null\n"
        "- price: cena jako číslo v Kč (např. '39,90 Kč' -> 39.9)\n"
        "- unit_label: balení nebo jednotka (např. '1000 g', '250 g', '1 kg', '1 l', '1 ks')\n"
        "- category: jedna z hodnot 'mléčné', 'maso', 'pečivo', 'ovoce-zelenina', 'trvanlivé', 'nápoje', 'drogerie'\n"
        "- valid_to: datum konce platnosti akce (YYYY-MM-DD) nebo null"
    )
    schema = {
        "type": "OBJECT",
        "nullable": True,
        "properties": {
            "name": {"type": "STRING"},
            "brand": {"type": "STRING", "nullable": True},
            "price": {"type": "NUMBER"},
            "unit_label": {"type": "STRING"},
            "category": {"type": "STRING"},
            "valid_to": {"type": "STRING", "nullable": True},
        },
        "required": ["name", "price"],
    }
    res = call_gemini([{"text": prompt}], schema, allow_backup=True, phase=f"page-{page_no}-detail-{idx}")
    return res if isinstance(res, dict) and res.get("name") else None


def extract_page_offers_from_text(
    store: str, flyer_title: str, page_no: int, page_text: str, today_str: str
) -> list[dict]:
    prompt = (
        f"Obchod: {store}, zdroj/leták: {flyer_title}, strana {page_no}.\n"
        f"Dnešní datum je {today_str}. Pokud je u platnosti jen den a měsíc (např. 20. 12. nebo 31. 1.), doplň správný rok vzhledem k dnešnímu datu.\n"
        f"Text strany:\n{page_text[:PAGE_TEXT_CHARS]}\n\n"
        f"Vytáhni max {MAX_OFFERS_PER_PAGE} akčních položek s cenou pro obchod {store} (pokud v textu žádné nejsou, vrať []):\n"
        "- name: název produktu\n"
        "- brand: značka produktu nebo null\n"
        "- price: cena jako číslo v Kč (např. 'od 34,90 Kč' -> 34.9)\n"
        "- unit_label: balení/jednotka (např. '250 g', '1 kg', '1 l', '1 ks')\n"
        "- category: jedna z hodnot 'mléčné', 'maso', 'pečivo', 'ovoce-zelenina', 'trvanlivé', 'nápoje', 'drogerie'\n"
        "- valid_to: datum konce platnosti akce/letáku (YYYY-MM-DD) nebo null"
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
            },
            "required": ["name", "price"],
        },
    }
    return call_gemini([{"text": prompt}], schema, allow_backup=True, phase=f"page-{page_no}-text")


def extract_page_offers_from_image(
    store: str, flyer_title: str, page_no: int, jpeg_bytes: bytes, today_str: str
) -> list[dict]:
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    prompt = (
        f"Obchod: {store}, zdroj/leták: {flyer_title}, strana {page_no} (v textu nebyly nalezeny položky). "
        f"Dnešní datum je {today_str}. Pokud je u platnosti jen den a měsíc (např. 20. 12. nebo 31. 1.), doplň správný rok vzhledem k dnešnímu datu.\n"
        f"Vytáhni max {MAX_OFFERS_PER_PAGE} akčních položek s cenou:\n"
        "- name: název produktu\n"
        "- brand: značka produktu nebo null\n"
        "- price: cena jako číslo v Kč\n"
        "- unit_label: balení/jednotka (např. '250 g', '1 kg', '1 l', '1 ks')\n"
        "- category: jedna z hodnot 'mléčné', 'maso', 'pečivo', 'ovoce-zelenina', 'trvanlivé', 'nápoje', 'drogerie'\n"
        "- valid_to: datum konce platnosti (YYYY-MM-DD) nebo null"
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
        allow_backup=True,
        phase=f"page-{page_no}-image",
    )


def resolve_illustration_url(name: str, category: str) -> str | None:
    haystack = f"{name or ''} {category or ''}".lower()
    for keywords, fname in KEYWORD_PLACEHOLDERS:
        if any(kw in haystack for kw in keywords):
            p = PLACEHOLDER_DIR / fname
            if p.exists():
                return f"./assets/placeholders/{fname}"

    cat_fname = CATEGORY_PLACEHOLDERS.get((category or "").strip().lower(), "trvanlive.jpg")
    p = PLACEHOLDER_DIR / cat_fname
    if p.exists():
        return f"./assets/placeholders/{cat_fname}"

    default_p = PLACEHOLDER_DIR / "default.jpg"
    if default_p.exists():
        return "./assets/placeholders/default.jpg"
    return None


def build_offer_id(store: str, name: str, unit_label: str) -> str:
    key_raw = f"{store.lower().strip()}|{name.lower().strip()}|{unit_label.lower().strip()}"
    digest = hashlib.sha1(key_raw.encode("utf-8")).hexdigest()[:8]
    slug = re.sub(r"[^a-z0-9]+", "-", f"{store}-{name}".lower()).strip("-")[:36]
    return f"auto-{slug}-{digest}"


def upsert_offer(existing_offers: list[dict], offer_obj: dict) -> list[dict]:
    existing = next((o for o in existing_offers if o.get("id") == offer_obj["id"]), None)
    if existing:
        offer_obj["first_seen_at"] = existing.get("first_seen_at") or offer_obj["updated_at"]
        image_url = existing.get("image_url")
        if isinstance(image_url, str) and image_url.startswith(("http://", "https://")):
            offer_obj["image_url"] = image_url
            if "image_checked_at" in existing:
                offer_obj["image_checked_at"] = existing["image_checked_at"]
    else:
        offer_obj["first_seen_at"] = offer_obj["updated_at"]
    filtered = [o for o in existing_offers if o.get("id") != offer_obj["id"]]
    filtered.append(offer_obj)
    return filtered


def record_price_history(price_history: dict, offer_obj: dict, today_str: str):
    key = offer_obj["name"].strip().lower()
    history = price_history.setdefault(key, [])
    entry = {"d": today_str, "p": offer_obj["price"], "s": offer_obj["store"]}
    if not history or history[-1].get("d") != today_str or history[-1].get("p") != offer_obj["price"]:
        history.append(entry)
    price_history[key] = history[-12:]


def normalize_valid_to(raw_val: str | None, now_dt: datetime) -> str | None:
    if not isinstance(raw_val, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_val.strip()):
        return None
    try:
        parsed_date = datetime.strptime(raw_val.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None

    today = now_dt.date()
    corrected_year = max(parsed_date.year, today.year)
    while corrected_year <= 9999:
        try:
            corrected_date = parsed_date.replace(year=corrected_year)
        except ValueError:
            corrected_year += 1
            continue
        if corrected_date >= today - timedelta(days=60):
            return corrected_date.isoformat()
        corrected_year += 1
    return None


def prune_expired_offers(offers: list[dict], now_dt: datetime) -> list[dict]:
    expiry_date = now_dt.date() - timedelta(days=1)
    kept = []
    for offer in offers:
        valid_to = offer.get("valid_to")
        if valid_to:
            try:
                if datetime.strptime(valid_to, "%Y-%m-%d").date() < expiry_date:
                    continue
            except (TypeError, ValueError):
                pass
        elif (updated_at := parse_iso_dt(offer.get("updated_at"))) and now_dt - updated_at > timedelta(days=14):
            continue
        kept.append(offer)
    return kept


def prune_expired_community_data(
    room_payload: dict, active_offers: list[dict]
) -> tuple[int, int]:
    active_ids = {str(offer.get("id")) for offer in active_offers if offer.get("id")}
    active_names = {
        str(offer.get("name") or "").strip().lower() for offer in active_offers
    }

    removed_tips = 0
    community_tips = room_payload.get("communityTips")
    if isinstance(community_tips, list):
        kept_tips = [
            tip
            for tip in community_tips
            if isinstance(tip, dict)
            and (
                str(tip.get("productId") or "") in active_ids
                or str(tip.get("productName") or "").strip().lower() in active_names
            )
        ]
        removed_tips = len(community_tips) - len(kept_tips)
        room_payload["communityTips"] = kept_tips

    removed_flames = 0
    community_flames = room_payload.get("communityFlames")
    if isinstance(community_flames, dict):
        kept_flames = {
            product_id: flames
            for product_id, flames in community_flames.items()
            if str(product_id) in active_ids
        }
        removed_flames = len(community_flames) - len(kept_flames)
        room_payload["communityFlames"] = kept_flames

    return removed_tips, removed_flames


def dismiss_cookies(page):
    for label in ("Přijmout vše", "Souhlasím", "Povolit vše", "Accept all", "OK"):
        try:
            btn = page.get_by_role("button", name=re.compile(label, re.I)).first
            if btn.is_visible(timeout=1000):
                btn.click(timeout=1200)
                page.wait_for_timeout(400)
                return
        except Exception:
            pass


def is_catalog_listing_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    return "/produkty" in parsed.path or "shop" in params


def is_stale_active_flyer(active_flyer: dict | None, page_url: str) -> bool:
    if not isinstance(active_flyer, dict) or not page_url:
        return False
    saved_u = (active_flyer.get("url") or "").strip()
    if not saved_u:
        return False
    saved_parsed = urlparse(saved_u)
    src_parsed = urlparse(page_url)
    if saved_parsed.netloc and src_parsed.netloc and saved_parsed.netloc != src_parsed.netloc:
        return True
    return False


def collect_detail_links(page, base_url: str) -> list[dict]:
    raw = page.eval_on_selector_all(
        "a.product-listing-row__detail-link[href], a[data-product-listing-detail-link][href]",
        """els => els.map(el => {
            const row = el.closest('[class*="product-listing-row"]') || el.parentElement;
            const rowText = row ? (row.innerText || '').trim().replace(/\\s+/g, ' ') : (el.innerText || '').trim();
            return {
                href: el.getAttribute('href') || '',
                title: (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 120),
                row_text: rowText.slice(0, 240)
            };
        })""",
    )
    seen = set()
    out = []
    for item in raw or []:
        href = (item.get("href") or "").strip()
        if not href:
            continue
        full_url = urljoin(base_url, href)
        if full_url in seen:
            continue
        seen.add(full_url)
        out.append({
            "url": full_url,
            "title": (item.get("title") or "").strip(),
            "row_text": (item.get("row_text") or "").strip(),
        })
    return out


def build_page_url(current_url: str, target_page: int) -> str | None:
    if not current_url:
        return None
    parsed = urlparse(current_url)

    new_path, count = re.subn(r"(/page/)\d+(?=/|$)", rf"\g<1>{target_page}", parsed.path, count=1)
    if count > 0:
        return urlunparse(parsed._replace(path=new_path))

    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if "page" in params or "shop" in params or "/produkty" in parsed.path:
        if target_page <= 1 and "page" not in params:
            return current_url
        params["page"] = str(target_page)
        return urlunparse(parsed._replace(query=urlencode(params)))

    return None


def detect_spread_step(body_text: str) -> int:
    m = re.search(r"\b(\d+)\s*-\s*(\d+)\s*/\s*\d+\b", body_text or "")
    if m:
        start_p, end_p = int(m.group(1)), int(m.group(2))
        if end_p > start_p:
            return max(1, end_p - start_p + 1)
    return 1


def reached_catalog_end(body_text: str) -> bool:
    m = re.search(r"(\d+)\s+produkt[ůu]\s+z\s+(\d+)", body_text or "", flags=re.I)
    if m:
        seen, total = int(m.group(1)), int(m.group(2))
        if total > 0 and seen >= total:
            return True
    return False


def capture_flyer_image(page) -> bytes:
    for selector in FLYER_CONTAINER_SELECTORS:
        try:
            loc = page.locator(selector).first
            if loc.is_visible(timeout=600):
                box = loc.bounding_box()
                if box and box.get("width", 0) >= 220 and box.get("height", 0) >= 220:
                    raw = loc.screenshot(type="png")
                    return compress_image_to_jpeg(raw)
        except Exception:
            pass
    raw = page.screenshot(type="png", full_page=False)
    return compress_image_to_jpeg(raw)


def _page_changed(page, before_text: str, before_shot_hash: str, before_url: str) -> bool:
    after_url = page.url or ""
    if after_url != before_url:
        return True
    after_text = re.sub(r"\s+", " ", page.inner_text("body") or "").strip()[:400]
    if after_text and after_text != before_text:
        return True
    try:
        after_shot = capture_flyer_image(page)
        after_hash = hashlib.md5(after_shot).hexdigest()
        if after_hash != before_shot_hash:
            return True
    except Exception:
        pass
    return False


def advance_to_next_page(
    page,
    current_page_num: int,
    step: int,
    before_text: str,
    before_shot_hash: str,
) -> tuple[bool, int]:
    before_url = page.url or ""
    candidate_page = current_page_num + max(1, step)
    next_url = build_page_url(before_url, candidate_page)
    if next_url and next_url != before_url:
        try:
            page.goto(next_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1200)
            if _page_changed(page, before_text, before_shot_hash, before_url):
                return True, candidate_page
        except Exception:
            pass

    for selector in (
        "a.product-listing__page",
        "button[aria-label*='další' i]",
        "button[aria-label*='next' i]",
        "a[aria-label*='další' i]",
        "a[aria-label*='next' i]",
        "[class*='next' i]",
    ):
        try:
            el = page.locator(selector).first
            if el.is_visible(timeout=600) and el.is_enabled():
                el.click(timeout=1500)
                page.wait_for_timeout(1000)
                if _page_changed(page, before_text, before_shot_hash, before_url):
                    return True, current_page_num + max(1, step)
        except Exception:
            pass

    try:
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(1000)
        if _page_changed(page, before_text, before_shot_hash, before_url):
            return True, current_page_num + max(1, step)
    except Exception:
        pass

    return False, current_page_num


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


def cleanup_supabase_community_tables(active_offers: list[dict]):
    try:
        active_ids = {
            str(offer.get("id"))
            for offer in active_offers
            if isinstance(offer, dict) and offer.get("id")
        }
        if not active_ids:
            print("[Supabase] Čištění komunitních tabulek přeskočeno: žádné aktivní nabídky.")
            return
        if not supabase_ready():
            print("[Supabase] Čištění komunitních tabulek přeskočeno: chybí konfigurace.")
            return

        headers = {
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
        }
        base_url = f"{SUPABASE_URL}/rest/v1"
        page_size = 1000

        def fetch_rows(table: str, select: str) -> list[dict]:
            rows = []
            offset = 0
            while True:
                response = requests.get(
                    f"{base_url}/{table}",
                    params={
                        "select": select,
                        "limit": page_size,
                        "offset": offset,
                    },
                    headers=headers,
                    timeout=30,
                )
                response.raise_for_status()
                page = response.json()
                if not isinstance(page, list):
                    raise ValueError(f"Neplatná odpověď z tabulky {table}.")
                rows.extend(row for row in page if isinstance(row, dict))
                if len(page) < page_size:
                    break
                offset += len(page)
            return rows

        def delete_product_ids(table: str, product_ids: list[str]):
            for start in range(0, len(product_ids), 100):
                batch = product_ids[start : start + 100]
                value_filter = "in.(" + ",".join(json.dumps(value) for value in batch) + ")"
                response = requests.delete(
                    f"{base_url}/{table}",
                    params={"product_id": value_filter},
                    headers=headers,
                    timeout=30,
                )
                response.raise_for_status()

        flame_rows = fetch_rows("regalio_flames", "product_id")
        inactive_flame_rows = [
            row for row in flame_rows
            if row.get("product_id") is not None
            and str(row.get("product_id")) not in active_ids
        ]
        inactive_flame_ids = sorted({
            str(row.get("product_id")) for row in inactive_flame_rows
        })
        delete_product_ids("regalio_flames", inactive_flame_ids)

        tip_rows = fetch_rows("regalio_community_tips", "id,product_id")
        inactive_tip_rows = [
            row for row in tip_rows
            if row.get("product_id") is not None
            and str(row.get("product_id")) not in active_ids
        ]
        inactive_tip_product_ids = sorted({
            str(row.get("product_id")) for row in inactive_tip_rows
        })
        delete_product_ids("regalio_community_tips", inactive_tip_product_ids)

        cutoff = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
        response = requests.delete(
            f"{base_url}/regalio_signals",
            params={"created_at": f"lt.{cutoff}"},
            headers=headers,
            timeout=30,
        )
        response.raise_for_status()
        print(
            "[Supabase] Komunitní tabulky vyčištěny: "
            f"{len(inactive_flame_rows)} plamínků, "
            f"{len(inactive_tip_rows)} doporučení odstraněno, signály starší než 45 dní."
        )
    except Exception as exc:
        print(f"[Supabase] Čištění komunitních tabulek selhalo: {exc}")


def recompute_algo_cache(active_offers: list[dict], now_iso: str):
    try:
        if not supabase_ready():
            print("[Supabase] Přepočet algoritmu přeskočen: chybí konfigurace.")
            return

        now_dt = parse_iso_dt(now_iso) or datetime.now(timezone.utc)
        cutoff = (now_dt - timedelta(days=30)).isoformat()
        headers = {
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
        }
        response = requests.get(
            f"{SUPABASE_URL}/rest/v1/regalio_signals",
            params={
                "select": "user_key,name_key,category,store_id,weight,created_at",
                "created_at": f"gte.{cutoff}",
                "order": "created_at.desc",
                "limit": 5000,
            },
            headers=headers,
            timeout=30,
        )
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("Neplatná odpověď při načítání signálů.")

        user_items: dict[str, dict[str, float]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            user_key = str(row.get("user_key") or "").strip()
            name_key = str(row.get("name_key") or "").strip()
            if not user_key or not name_key:
                continue
            try:
                weight = float(row.get("weight") or 0)
            except (TypeError, ValueError):
                continue
            items = user_items.setdefault(user_key, {})
            items[name_key] = items.get(name_key, 0.0) + weight

        item_users: dict[str, int] = {}
        cooccurrence_scores: dict[str, dict[str, int]] = {}
        users_count = 0
        for item_weights in user_items.values():
            keys = sorted(key for key, weight in item_weights.items() if weight > 0)
            if not keys:
                continue
            users_count += 1
            for key in keys:
                item_users[key] = item_users.get(key, 0) + 1
                cooccurrence_scores.setdefault(key, {})
            for index, key in enumerate(keys):
                for other_key in keys[index + 1 :]:
                    cooccurrence_scores[key][other_key] = (
                        cooccurrence_scores[key].get(other_key, 0) + 1
                    )
                    other_scores = cooccurrence_scores.setdefault(other_key, {})
                    other_scores[key] = other_scores.get(key, 0) + 1

        cooccurrence = {
            key: [
                {"k": other_key, "s": score}
                for other_key, score in sorted(
                    related.items(), key=lambda item: (-item[1], item[0])
                )[:8]
            ]
            for key, related in cooccurrence_scores.items()
        }
        popular_keys = [
            {"k": key, "s": score}
            for key, score in sorted(
                item_users.items(), key=lambda item: (-item[1], item[0])
            )[:50]
        ]
        payload = {
            "cooccurrence": cooccurrence,
            "popular_keys": popular_keys,
            "users_count": users_count,
            "updated_at": now_iso,
        }
        upsert_headers = {
            **headers,
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal",
        }
        response = requests.post(
            f"{SUPABASE_URL}/rest/v1/regalio_algo_cache",
            params={"on_conflict": "cache_key"},
            headers=upsert_headers,
            json={"cache_key": "global_v1", "payload": payload},
            timeout=30,
        )
        response.raise_for_status()
        print(
            "[Supabase] Cache doporučení přepočítána: "
            f"{len(item_users)} položek, {users_count} uživatelů, "
            f"{len(rows)} signálů."
        )
    except Exception as exc:
        print(f"[Supabase] Přepočet cache doporučení selhal: {exc}")


def persist_progress(
    state: dict,
    room_payload: dict,
    existing_offers: list[dict],
    price_history: dict,
    added_or_updated: int,
    now_iso: str,
):
    state["last_run"] = now_iso
    state["last_sync_count"] = added_or_updated
    save_json(STATE_FILE, state)

    room_payload["offers"] = existing_offers
    room_payload["price_history"] = price_history
    room_payload["flyer_sync_status"] = {
        "last_run": now_iso,
        "updated_offers": added_or_updated,
        "stores": state["stores"],
    }
    room_payload["updated_at"] = now_iso
    supabase_upsert_room_row(ROOM_CODE, room_payload, now_iso)


def normalize_offer_item(
    store: str, item: dict, source_tag: str, now_iso: str, now_dt: datetime
) -> dict | None:
    name = (item.get("name") or "").strip()
    try:
        price = float(item.get("price") or 0)
    except (TypeError, ValueError):
        price = 0.0
    if not name or price <= 0:
        return None
    brand = (item.get("brand") or "").strip() or None
    unit_label = (item.get("unit_label") or "1 ks").strip()
    category = (item.get("category") or "trvanlivé").strip()
    offer_id = build_offer_id(store, name, unit_label)
    return {
        "id": offer_id,
        "store": store,
        "name": name,
        "brand": brand,
        "price": price,
        "unit_label": unit_label,
        "category": category,
        "valid_to": normalize_valid_to(item.get("valid_to"), now_dt),
        "image_url": resolve_illustration_url(name, category),
        "source": source_tag,
        "updated_at": now_iso,
    }


def select_batch_sources(sources: list[dict], state_stores: dict, run_counter: int, now_dt: datetime) -> list[dict]:
    if not sources:
        return []
    start_idx = (run_counter * MAX_STORES_PER_RUN) % len(sources)
    rotated = sources[start_idx:] + sources[:start_idx]

    active_candidates = []
    ready_candidates = []
    for src in rotated:
        st_name = src.get("store", "Obchod")
        st_state = state_stores.get(st_name, {})
        if st_state.get("active_flyer"):
            active_candidates.append(src)
        else:
            in_cd, _ = is_store_in_cooldown(st_state, now_dt)
            if not in_cd:
                ready_candidates.append(src)

    prioritized = active_candidates + ready_candidates
    if not prioritized:
        return rotated[:MAX_STORES_PER_RUN]
    return prioritized[:MAX_STORES_PER_RUN]


def main():
    started_at = time.monotonic()
    now_dt = datetime.now(timezone.utc)
    today_str = now_dt.date().isoformat()
    now_iso = now_dt.isoformat()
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
    existing_offer_count = len(existing_offers)
    existing_offers = prune_expired_offers(existing_offers, now_dt)
    removed_tips, removed_flames = prune_expired_community_data(room_payload, existing_offers)
    print(f"Odstraněno prošlých nabídek po načtení: {existing_offer_count - len(existing_offers)}")
    print(f"Odstraněno prošlých komunitních dat po načtení: {removed_tips} doporučení, {removed_flames} plamínků")
    price_history = (
        room_payload.get("price_history")
        if isinstance(room_payload.get("price_history"), dict)
        else {}
    )
    remote_sync = (
        room_payload.get("flyer_sync_status")
        if isinstance(room_payload.get("flyer_sync_status"), dict)
        else {}
    )
    remote_stores = remote_sync.get("stores") if isinstance(remote_sync.get("stores"), dict) else {}

    for st_name, st_val in remote_stores.items():
        if st_name not in state["stores"] and isinstance(st_val, dict):
            state["stores"][st_name] = st_val

    run_counter = int(state.get("run_counter", 0))
    state["run_counter"] = run_counter + 1

    batch_sources = select_batch_sources(sources, state["stores"], run_counter, now_dt)
    added_or_updated = 0
    quota_hit = False

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1366, "height": 900},
            locale="cs-CZ",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        for src in batch_sources:
            if quota_hit:
                break
            if time.monotonic() - started_at > MAX_RUN_SECONDS:
                print("[Limit] Dosažen časový limit běhu před zpracováním dalšího obchodu.")
                break

            store = src.get("store", "Obchod")
            page_url = src.get("page_url", "")
            store_state = state["stores"].get(store, {})
            completed_flyers = list(store_state.get("completed_flyers") or [])
            last_completed_at = store_state.get("last_completed_at")
            active_flyer = store_state.get("active_flyer")

            if is_stale_active_flyer(active_flyer, page_url):
                print(
                    f"[{store}] Resetuji starý rozpracovaný záznam '{active_flyer.get('url')}' "
                    f"(neodpovídá zdroji {page_url})."
                )
                active_flyer = None

            in_cd, remaining_h = is_store_in_cooldown(
                {**store_state, "active_flyer": active_flyer},
                now_dt,
            )
            if in_cd:
                print(
                    f"[{store}] Katalog již byl dokončen nedávno, přeskakuji bez volání API "
                    f"(zbývá ~{remaining_h:.1f} h cooldownu)."
                )
                continue

            eval_summary = store_state.get("last_eval") or {
                "new_flyer_detected": False,
                "estimated_next_flyer_date": None,
                "reason": "Bez nového letáku",
            }

            try:
                page.goto(page_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1200)
                dismiss_cookies(page)

                if not active_flyer and is_catalog_listing_url(page.url):
                    active_flyer = {
                        "title": f"{store} – akční produkty",
                        "url": page.url,
                        "current_page": 1,
                    }
                    eval_summary = {
                        "new_flyer_detected": True,
                        "estimated_next_flyer_date": None,
                        "reason": f"Katalog akčního zboží pro {store}",
                    }
                    print(f"[{store}] Přímý katalog zboží: {page.url}")

                if not active_flyer:
                    overview_text = re.sub(r"\s+", " ", page.inner_text("body") or "").strip()
                    raw_links = page.eval_on_selector_all(
                        "a[href]",
                        """els => els.slice(0, 80).map(e => ({
                            text: (e.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 120),
                            href: e.getAttribute('href') || ''
                        }))""",
                    )
                    links = [
                        {"text": item["text"], "href": urljoin(page_url, item["href"])}
                        for item in (raw_links or [])
                        if item.get("href")
                    ]
                    try:
                        time.sleep(PAUSE_BETWEEN_CALLS)
                        decision = pick_new_flyer(store, overview_text, links, store_state, now_iso)
                        eval_summary = {
                            "new_flyer_detected": bool(decision.get("has_new_flyer")),
                            "estimated_next_flyer_date": decision.get("estimated_next_flyer_date"),
                            "reason": decision.get("reason") or "Vyhodnoceno",
                        }
                        print(f"[{store}] {eval_summary['reason']}")

                        if decision.get("has_new_flyer"):
                            title = (decision.get("flyer_title") or f"{store} leták").strip()
                            target_url = decision.get("flyer_url") or page_url
                            link_txt = (decision.get("link_text") or "").strip()

                            if target_url and target_url != page.url:
                                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                                page.wait_for_timeout(1400)
                            elif link_txt and "/produkty" not in page.url:
                                try:
                                    page.get_by_text(link_txt, exact=False).first.click(timeout=2500)
                                    page.wait_for_timeout(1400)
                                except Exception:
                                    pass

                            print(f"[{store}] Otevřený cíl letáku/katalogu '{title}': {page.url}")
                            active_flyer = {
                                "title": title,
                                "url": page.url,
                                "current_page": 1,
                            }
                    except QuotaExceededError as qexc:
                        print(f"[{store}] Dosažen limit Gemini API (429): {qexc}. Ukončuji běh pro další slot.")
                        eval_summary["reason"] = "Limit API (429) – odloženo na další běh"
                        quota_hit = True
                    except Exception as pexc:
                        print(f"[{store}] Výběr letáku selhal: {pexc}")
                        eval_summary["reason"] = f"Výběr letáku selhal: {pexc}"

                if active_flyer and not quota_hit:
                    cur_page_num = int(active_flyer.get("current_page") or 1)
                    saved_url = active_flyer.get("url") or page_url
                    target_page_url = build_page_url(saved_url, cur_page_num) or saved_url

                    if target_page_url and page.url != target_page_url:
                        page.goto(target_page_url, wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_timeout(1200)

                    pages_scanned_this_run = 0
                    consecutive_failures = 0

                    while pages_scanned_this_run < MAX_PAGES_PER_FLYER_RUN and not quota_hit:
                        if time.monotonic() - started_at > MAX_RUN_SECONDS:
                            print(f"[{store}] Dosažen časový limit během procházení na straně {cur_page_num}.")
                            break

                        listing_url = page.url
                        p_text = re.sub(r"\s+", " ", page.inner_text("body") or "").strip()
                        step = detect_spread_step(p_text)
                        detail_links = collect_detail_links(page, listing_url)

                        page_offers = []
                        source_tag = "playwright-detail+list"
                        extraction_ok = False
                        details_read = 0

                        if detail_links:
                            for idx, d_item in enumerate(detail_links[:MAX_DETAILS_PER_PAGE], start=1):
                                if time.monotonic() - started_at > MAX_RUN_SECONDS - 15:
                                    break
                                try:
                                    page.goto(d_item["url"], wait_until="domcontentloaded", timeout=25000)
                                    page.wait_for_timeout(800)
                                    d_text = re.sub(r"\s+", " ", page.inner_text("body") or "").strip()
                                    time.sleep(PAUSE_BETWEEN_CALLS)
                                    parsed_d = extract_detail_offer_from_text(
                                        store, cur_page_num, idx, d_text, today_str
                                    )
                                    if parsed_d:
                                        page_offers.append(parsed_d)
                                        details_read += 1
                                        extraction_ok = True
                                except QuotaExceededError as qexc:
                                    print(f"[{store}] Limit API (429) na straně {cur_page_num} detail #{idx}: {qexc}")
                                    quota_hit = True
                                    break
                                except Exception as dexc:
                                    print(f"[{store}] Strana {cur_page_num} detail #{idx} selhal: {dexc}")

                            if page.url != listing_url:
                                page.goto(listing_url, wait_until="domcontentloaded", timeout=30000)
                                page.wait_for_timeout(900)
                                p_text = re.sub(r"\s+", " ", page.inner_text("body") or "").strip()

                            if len(detail_links) > MAX_DETAILS_PER_PAGE and not quota_hit:
                                try:
                                    time.sleep(PAUSE_BETWEEN_CALLS)
                                    list_offers = extract_page_offers_from_text(
                                        store, active_flyer["title"], cur_page_num, p_text, today_str
                                    )
                                    existing_names = {
                                        (o.get("name") or "").strip().lower() for o in page_offers
                                    }
                                    for lo in list_offers:
                                        lname = (lo.get("name") or "").strip().lower()
                                        if lname and lname not in existing_names:
                                            page_offers.append(lo)
                                            existing_names.add(lname)
                                    extraction_ok = True
                                except QuotaExceededError as qexc:
                                    print(f"[{store}] Limit API (429) na straně {cur_page_num} zbytek seznamu: {qexc}")
                                    quota_hit = True
                                except Exception as lexc:
                                    print(f"[{store}] Strana {cur_page_num} zbytek seznamu selhal: {lexc}")
                        else:
                            source_tag = "playwright-text"
                            try:
                                time.sleep(PAUSE_BETWEEN_CALLS)
                                page_offers = extract_page_offers_from_text(
                                    store, active_flyer["title"], cur_page_num, p_text, today_str
                                )
                                extraction_ok = True
                            except QuotaExceededError as qexc:
                                print(f"[{store}] Limit API (429) na straně {cur_page_num} text: {qexc}")
                                quota_hit = True
                            except Exception as texc:
                                print(f"[{store}] Strana {cur_page_num} text selhal: {texc}")

                            if not page_offers and not quota_hit:
                                shot_bytes = capture_flyer_image(page)
                                source_tag = "playwright-image-fallback"
                                try:
                                    time.sleep(PAUSE_BETWEEN_CALLS)
                                    page_offers = extract_page_offers_from_image(
                                        store, active_flyer["title"], cur_page_num, shot_bytes, today_str
                                    )
                                    extraction_ok = True
                                except QuotaExceededError as qexc:
                                    print(f"[{store}] Limit API (429) na straně {cur_page_num} obrázek: {qexc}")
                                    quota_hit = True
                                except Exception as iexc:
                                    print(f"[{store}] Strana {cur_page_num} obrázek selhal: {iexc}")
                                    page_offers = []

                        saved_on_page = 0
                        for item in page_offers[:MAX_OFFERS_PER_PAGE]:
                            offer_obj = normalize_offer_item(store, item, source_tag, now_iso, now_dt)
                            if not offer_obj:
                                continue
                            existing_offers = upsert_offer(existing_offers, offer_obj)
                            record_price_history(price_history, offer_obj, today_str)
                            added_or_updated += 1
                            saved_on_page += 1

                        if saved_on_page > 0 or not quota_hit:
                            print(
                                f"[{store}] '{active_flyer['title']}' strana {cur_page_num} ({source_tag}, detaily: {details_read}) "
                                f"-> {saved_on_page} položek | url={page.url}"
                            )

                        if quota_hit:
                            print(f"[{store}] Ukládám rozpracovanou stranu {cur_page_num} kvůli limitu API (429).")
                            state["stores"][store] = {
                                "last_checked": now_iso,
                                "last_completed_at": last_completed_at,
                                "last_eval": eval_summary,
                                "completed_flyers": completed_flyers[-30:],
                                "active_flyer": active_flyer,
                            }
                            persist_progress(state, room_payload, existing_offers, price_history, added_or_updated, now_iso)
                            break

                        if extraction_ok:
                            consecutive_failures = 0
                        else:
                            consecutive_failures += 1
                            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                                print(
                                    f"[{store}] {consecutive_failures}× po sobě selhala extrakce, "
                                    f"ukončuji dávku na straně {cur_page_num}."
                                )
                                break

                        pages_scanned_this_run += 1

                        if reached_catalog_end(p_text):
                            print(f"[{store}] Dosažen konec katalogu u '{active_flyer['title']}'.")
                            if active_flyer["title"] not in completed_flyers:
                                completed_flyers.append(active_flyer["title"])
                            active_flyer = None
                            last_completed_at = now_iso
                            state["stores"][store] = {
                                "last_checked": now_iso,
                                "last_completed_at": last_completed_at,
                                "last_eval": eval_summary,
                                "completed_flyers": completed_flyers[-30:],
                                "active_flyer": active_flyer,
                            }
                            persist_progress(state, room_payload, existing_offers, price_history, added_or_updated, now_iso)
                            break

                        shot_bytes = capture_flyer_image(page)
                        shot_hash = hashlib.md5(shot_bytes).hexdigest()
                        before_text = p_text[:400]
                        moved, next_page_num = advance_to_next_page(
                            page, cur_page_num, step, before_text, shot_hash
                        )

                        if not moved:
                            print(
                                f"[{store}] Posun na další stranu u '{active_flyer['title']}' se nepodařil (ponechávám rozpracováno pro další běh)."
                            )
                            state["stores"][store] = {
                                "last_checked": now_iso,
                                "last_completed_at": last_completed_at,
                                "last_eval": eval_summary,
                                "completed_flyers": completed_flyers[-30:],
                                "active_flyer": active_flyer,
                            }
                            persist_progress(state, room_payload, existing_offers, price_history, added_or_updated, now_iso)
                            break

                        cur_page_num = next_page_num
                        active_flyer["url"] = page.url
                        active_flyer["current_page"] = cur_page_num
                        state["stores"][store] = {
                            "last_checked": now_iso,
                            "last_completed_at": last_completed_at,
                            "last_eval": eval_summary,
                            "completed_flyers": completed_flyers[-30:],
                            "active_flyer": active_flyer,
                        }
                        persist_progress(state, room_payload, existing_offers, price_history, added_or_updated, now_iso)

            except Exception as exc:
                print(f"[{store}] Chyba při procházení: {exc}")
                eval_summary["reason"] = f"Chyba: {exc}"

            state["stores"][store] = {
                "last_checked": now_iso,
                "last_completed_at": last_completed_at,
                "last_eval": eval_summary,
                "completed_flyers": completed_flyers[-30:],
                "active_flyer": active_flyer,
            }

        browser.close()

    remaining_offer_count = len(existing_offers)
    existing_offers = prune_expired_offers(existing_offers, now_dt)
    removed_tips, removed_flames = prune_expired_community_data(room_payload, existing_offers)
    print(f"Odstraněno prošlých nabídek před závěrečným uložením: {remaining_offer_count - len(existing_offers)}")
    print(f"Odstraněno prošlých komunitních dat před závěrečným uložením: {removed_tips} doporučení, {removed_flames} plamínků")
    persist_progress(state, room_payload, existing_offers, price_history, added_or_updated, now_iso)
    cleanup_supabase_community_tables(existing_offers)
    recompute_algo_cache(existing_offers, now_iso)
    print(
        f"Hotovo. V této dávce: {len(batch_sources)}/{len(sources)}, "
        f"upraveno/přidáno: {added_or_updated} (celkem v nabídce: {len(existing_offers)})"
    )


if __name__ == "__main__":
    main()

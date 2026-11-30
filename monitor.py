#!/usr/bin/env python3
"""
Surveillance de recherches Cash Converters (site PrestaShop) avec alertes Telegram.

Pour chaque lien de watches.json : nouveaux produits, changements de prix et, en option,
produits retirés. Filtres facultatifs par titre (mots obligatoires / exclus) et par magasin.
Le magasin est lu dans la liste des résultats ; la page d'une annonce n'est jamais ouverte.
Chaque passage est noté dans status.json (historique affiché dans l'app).

  python monitor.py            exécution normale (celle de GitHub Actions)
  python monitor.py --test     affiche ce que le script trouve, sans rien enregistrer ni envoyer
  python monitor.py --inspect  diagnostic détaillé (champs lus, magasin détecté), sans rien enregistrer
  python monitor.py --dump     enregistre les réponses brutes du site dans debug/

Variable d'environnement ONLY_SEARCH : adresse d'un lien pour ne vérifier que celui-là.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
WATCHES_FILE = ROOT / "watches.json"
STATE_FILE = ROOT / "state.json"
STATUS_FILE = ROOT / "status.json"
DEBUG_DIR = ROOT / "debug"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TIMEOUT = 15                # secondes par requête
PAUSE = 1                   # pause entre deux requêtes, seulement en mode diagnostic
MAX_PARALLEL = 6            # liens vérifiés en même temps
RESULTS_PER_PAGE = 48       # demandé au site, ignoré s'il ne l'accepte pas
FAIL_ALERT_THRESHOLD = 3    # échecs consécutifs avant une alerte Telegram
HEARTBEAT_DAYS = 30         # écrit une date dans state.json au moins une fois par mois
MAX_MESSAGES_PER_RUN = 10   # au-delà, les changements restants sont résumés
PRICE_HISTORY_LEN = 20      # nombre de prix gardés par produit
STATUS_RUNS_PER_SEARCH = 30 # passages gardés dans l'historique de chaque lien
STATUS_GLOBAL_RUNS = 50     # passages gardés dans l'historique général
INTERVAL_MINUTES = 15       # fréquence du réveil cron-job.org (modifiable : "interval_minutes" dans watches.json)
AJAX_FLAGS = ("from-xhr", "ajax")
HTML_HEADERS = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
JSON_HEADERS = {"Accept": "application/json, text/javascript, */*; q=0.01", "X-Requested-With": "XMLHttpRequest"}

# Pause nocturne : aucune vérification automatique sur ce créneau (heure locale, changement
# d'heure été/hiver compris). Modifiable dans watches.json avec une clé "quiet_hours",
# ou désactivable avec "quiet_hours": null. Les lancements manuels passent outre.
DEFAULT_QUIET_HOURS = {"start": "00:00", "end": "07:00", "timezone": "Europe/Brussels"}

# Repérage du magasin d'une annonce
STORE_LABEL_RE = re.compile(r"magasin|boutique|store|point de vente|localisation|emplacement|\blieu\b|ville|agence", re.I)
LABELLED_LOCATION_RE = re.compile(
    r"(?:magasin|boutique|point de vente|disponible (?:au|en|dans le) magasin(?: de)?)\s*:\s*"
    r"(?:cash\s*converters\s*)?([^\n|•;,()]{2,40})", re.I)
BRAND_LOCATION_RE = re.compile(
    r"Cash\s*Converters\s+(?!Belg|BE\b|Group|SA\b|sprl|srl)([A-ZÀ-Ý][\w'’\-]+(?:[ \-][A-ZÀ-Ý][\w'’\-]+)?)")


class FetchError(Exception):
    """La page n'a pas pu être récupérée ou lue."""


# ------------------------------------------------------------------ utilitaires

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def days_since(iso_day: str | None) -> float:
    if not iso_day:
        return float("inf")
    try:
        return (date.today() - date.fromisoformat(iso_day[:10])).days
    except ValueError:
        return float("inf")


def with_params(url: str, **extra) -> str:
    """Ajoute ou remplace des paramètres dans l'URL en gardant les autres."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in extra]
    query += [(k, str(v)) for k, v in extra.items()]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def to_float(value) -> float | None:
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def parse_price(text) -> float | None:
    """Lit un prix affiché : « 1 049,00 € », « 899,99 € », « 1.049,00 € »…"""
    if text is None:
        return None
    s = str(text).replace("\xa0", " ").replace("\u202f", " ")
    match = re.search(r"\d[\d .,']*", s)
    if not match:
        return None
    num = match.group(0).strip().rstrip(".,").replace(" ", "").replace("'", "")
    if "," in num and "." in num:
        if num.rfind(",") > num.rfind("."):
            num = num.replace(".", "").replace(",", ".")
        else:
            num = num.replace(",", "")
    elif "," in num:
        num = num.replace(",", ".") if num.count(",") == 1 else num.replace(",", "")
    elif num.count(".") > 1 or (num.count(".") == 1 and len(num.split(".")[1]) == 3):
        num = num.replace(".", "")
    return to_float(num)


def fmt_eur(x: float | None) -> str:
    if x is None:
        return "prix inconnu"
    return f"{x:,.2f}".replace(",", " ").replace(".", ",") + " €"


def fmt_diff(d: float) -> str:
    return ("+" if d > 0 else "−") + fmt_eur(abs(d))


def esc(text) -> str:
    return html.escape(str(text or ""), quote=False)


def valid_http(url) -> str | None:
    return url if isinstance(url, str) and url.startswith(("http://", "https://")) else None


# ------------------------------------------------------------------ filtres

NO_FILTERS = {"include": [], "exclude": [], "stores": []}


def normalize_text(text) -> str:
    """« Galaxy Watch9 44mm » → « galaxy watch 9 44 mm », entouré d'espaces pour comparer des mots entiers."""
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return f" {s} "


def split_terms(values) -> list[str]:
    """Liste ou texte séparé par des virgules → termes nettoyés (casse d'origine conservée)."""
    if isinstance(values, str):
        values = values.split(",")
    if not isinstance(values, list):
        return []
    seen, out = set(), []
    for value in values:
        if not isinstance(value, str) or not normalize_text(value).strip():
            continue
        key = normalize_text(value)
        if key not in seen:
            seen.add(key)
            out.append(value.strip())
    return out


def search_filters(search: dict) -> dict:
    """Filtres d'un lien, sous une forme stable (sert aussi à détecter leur modification)."""
    def canon(values) -> list[str]:
        return sorted(normalize_text(v).strip() for v in split_terms(values))
    return {"include": canon(search.get("include")), "exclude": canon(search.get("exclude")),
            "stores": canon(search.get("stores"))}


def matches_filters(name: str, filters: dict) -> bool:
    text = normalize_text(name)
    if any(f" {term} " not in text for term in filters["include"]):
        return False
    return not any(f" {term} " in text for term in filters["exclude"])


def matches_store(location: str | None, filters: dict) -> bool:
    """Sans filtre de magasin, ou si le magasin est inconnu, l'annonce est gardée (pour ne rien rater)."""
    if not filters.get("stores") or not location:
        return True
    loc = normalize_text(location)
    return any(f" {store} " in loc or loc.strip() in store for store in filters["stores"])


# ------------------------------------------------------------------ magasin des annonces

def pretty_store(text: str) -> str:
    """« BERCHEM STE-AGATHE » → « Berchem Ste-Agathe » (le site écrit les magasins en majuscules)."""
    if not text.isupper():
        return text
    return re.sub(r"[^\W\d_]+", lambda m: m.group(0).capitalize(), text.lower())


def clean_location(value) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip(" :-–|.")
    text = re.sub(r"^(?:storefront|store|place|location_on)\s+", "", text, flags=re.I)  # nom d'une icône
    text = re.sub(r"^cash\s*converters\s*", "", text, flags=re.I).strip()
    return pretty_store(text[:60]) or None


def location_from_features(features) -> str | None:
    if isinstance(features, dict):
        features = list(features.values())
    for feature in features if isinstance(features, list) else []:
        if isinstance(feature, dict) and STORE_LABEL_RE.search(str(feature.get("name") or "")):
            location = clean_location(feature.get("value"))
            if location:
                return location
    return None


def location_from_text(text: str, store_names: list[str]) -> str | None:
    if not text:
        return None
    norm = normalize_text(text)
    for store in store_names:
        if normalize_text(store) in norm:
            return store
    for regex in (LABELLED_LOCATION_RE, BRAND_LOCATION_RE):
        match = regex.search(text)
        if match:
            location = clean_location(match.group(1))
            if location:
                return location
    return None


def find_locations(items: list[dict], known: dict, store_names: list[str]) -> None:
    """Complète item["location"] à partir de la liste des résultats uniquement
    (la page de l'annonce n'est jamais ouverte). Introuvable : rien n'est affiché."""
    for item in items:
        if not item.get("location"):
            old = known.get(item["id"]) or {}
            item["location"] = location_from_text(item.get("context", ""), store_names) or old.get("location")


# ------------------------------------------------------------------ Telegram

def telegram_call(method: str, payload: dict) -> bool:
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/{method}"
    for _ in range(3):
        try:
            r = requests.post(url, data=payload, timeout=20)
        except requests.RequestException as e:
            # Le message d'erreur contient l'URL, donc le token : on ne l'affiche pas.
            print(f"Telegram {method} : erreur réseau ({type(e).__name__})", file=sys.stderr)
            return False
        if r.status_code == 429:
            try:
                wait = int(r.json().get("parameters", {}).get("retry_after", 5))
            except (ValueError, AttributeError):
                wait = 5
            time.sleep(min(wait, 30))
            continue
        if not r.ok:
            print(f"Telegram {method} : HTTP {r.status_code} {r.text[:200]}", file=sys.stderr)
        return r.ok
    return False


def notify(text: str, photo: str | None = None, link: str | None = None,
           button: str = "Voir le produit") -> None:
    if not os.environ.get("TELEGRAM_TOKEN") or not os.environ.get("TELEGRAM_CHAT_ID"):
        print("--- notification (Telegram non configuré) ---\n" + text + "\n")
        return
    payload = {"chat_id": os.environ["TELEGRAM_CHAT_ID"], "parse_mode": "HTML"}
    if valid_http(link):
        payload["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": button, "url": link}]]})
    sent = bool(valid_http(photo)) and telegram_call(
        "sendPhoto", {**payload, "photo": photo, "caption": text})
    if not sent:
        telegram_call("sendMessage", {**payload, "text": text})


def location_line(location: str | None) -> str:
    return f"\n📍 {esc(location)}" if location else ""


def msg_new(search_name: str, item: dict) -> str:
    return (f"🆕 <b>Nouveau produit</b> · {esc(search_name)}\n\n"
            f"{esc(item['name']) or 'Produit sans nom'}\n"
            f"💶 <b>{fmt_eur(item['price'])}</b>{location_line(item.get('location'))}")


def msg_price(search_name: str, item: dict, old_price: float) -> str:
    diff = item["price"] - old_price
    icon, label = ("📉", "Baisse de prix") if diff < 0 else ("📈", "Hausse de prix")
    return (f"{icon} <b>{label}</b> · {esc(search_name)}\n\n"
            f"{esc(item['name'])}\n"
            f"<s>{fmt_eur(old_price)}</s> → <b>{fmt_eur(item['price'])}</b> ({fmt_diff(diff)})"
            f"{location_line(item.get('location'))}")


def msg_removed(search_name: str, entry: dict) -> str:
    return (f"❌ <b>Plus en ligne</b> (vendu ?) · {esc(search_name)}\n\n"
            f"{esc(entry.get('name'))}\nDernier prix : {fmt_eur(entry.get('price'))}"
            f"{location_line(entry.get('location'))}")


# ------------------------------------------------------------------ lecture du site

def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept-Language": "fr-BE,fr;q=0.9,en;q=0.6",
    })
    return session


def product_from_json(p: dict, base_url: str) -> dict | None:
    pid = str(p.get("id_product") or p.get("id") or "").strip()
    if not pid:
        return None
    attr = str(p.get("id_product_attribute") or "0")
    if attr not in ("", "0"):
        pid = f"{pid}-{attr}"
    price = to_float(p.get("price_amount"))
    if price is None:
        price = parse_price(p.get("price"))
    image = None
    cover = p.get("cover")
    if isinstance(cover, dict):
        image = (cover.get("large") or {}).get("url") or (cover.get("medium") or {}).get("url")
    link = p.get("url") or p.get("link") or ""
    features = p.get("features") if isinstance(p.get("features"), list) else []
    context = " | ".join(
        [str(p.get("name") or "")]
        + [f"{f.get('name')}: {f.get('value')}" for f in features if isinstance(f, dict)]
        + [str(p.get(k) or "") for k in ("description_short", "manufacturer_name", "supplier_name")])
    return {
        "id": pid,
        "name": re.sub(r"\s+", " ", str(p.get("name") or "")).strip(),
        "price": price,
        "url": urljoin(base_url, link) if link else "",
        "image": valid_http(image),
        "location": location_from_features(p.get("features")) or location_from_features(p.get("grouped_features")),
        "context": BeautifulSoup(context, "html.parser").get_text(" ", strip=True)[:800],
    }


def fetch_json_page(session: requests.Session, url: str, page: int, flags) -> tuple[dict | None, str | None]:
    """Demande la version JSON de la liste (fonctionnalité standard de PrestaShop)."""
    for flag in flags:
        r = session.get(with_params(url, page=page, resultsPerPage=RESULTS_PER_PAGE, **{flag: 1}),
                        headers=JSON_HEADERS, timeout=TIMEOUT)
        if r.status_code != 200:
            continue
        try:
            data = r.json()
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("products"), list):
            return data, flag
    return None, None


def parse_html_listing(page_html: str, page_url: str) -> tuple[list[dict], str | None]:
    """Lit la liste HTML (structure standard des thèmes PrestaShop)."""
    soup = BeautifulSoup(page_html, "html.parser")
    scope = soup.select_one("#js-product-list") or soup.select_one("#products") or soup
    items, seen = [], set()
    for el in scope.select("[data-id-product]"):
        pid = str(el.get("data-id-product") or "").strip()
        if not pid or pid == "0" or pid in seen:
            continue
        seen.add(pid)
        for icon in el.select("i.material-icons, .material-icons, svg"):
            icon.decompose()  # « storefront » est le nom de l'icône de boutique, pas du texte
        title = el.select_one(".product-title a, .product-title, .product-name a, .product-name, h2 a, h3 a")
        if title is not None and title.name == "a" and title.get("href"):
            link = title
        else:
            link = el.select_one("a[href]")
        price = None
        price_el = el.select_one('[itemprop="price"]') or el.select_one(".price, .product-price")
        if price_el is not None:
            price = to_float(price_el.get("content")) or parse_price(price_el.get_text(" ", strip=True))
        image = None
        img = el.select_one("img")
        if img is not None:
            src = img.get("data-full-size-image-url") or img.get("data-src") or img.get("src")
            image = valid_http(urljoin(page_url, src)) if src else None
        # Cash Converters : <span class="magasin"><i class="material-icons">storefront</i> ANS-ROCOURT</span>
        store_el = el.select_one(".magasin") or el.select_one(
            "[class*='magasin'], [class*='store-name'], [class*='shop-name'], [class*='location']")
        items.append({
            "id": pid,
            "name": title.get_text(" ", strip=True) if title is not None else "",
            "price": price,
            "url": urljoin(page_url, link["href"]) if link is not None else "",
            "image": image,
            "location": clean_location(store_el.get_text(" ", strip=True)) if store_el is not None else None,
            "context": el.get_text("\n", strip=True)[:800],
        })
    nxt = soup.select_one('a[rel~="next"]')
    next_url = None
    if nxt is not None and nxt.get("href") and "disabled" not in (nxt.get("class") or []):
        next_url = urljoin(page_url, nxt["href"])
    return items, next_url


def displayed_cards(data: dict, url: str) -> dict[str, dict]:
    """La réponse JSON contient aussi la liste telle qu'elle s'affiche (« rendered_products ») :
    c'est là que se trouve le magasin visible sous chaque annonce."""
    rendered = data.get("rendered_products")
    if not isinstance(rendered, str) or not rendered.strip():
        return {}
    cards, _ = parse_html_listing(rendered, url)
    return {card["id"]: card for card in cards}


def merge_card(item: dict, card: dict | None) -> None:
    if not card:
        return
    if not item.get("location") and card.get("location"):
        item["location"] = card["location"]
    item["context"] = f"{card.get('context', '')} | {item.get('context', '')}"[:1200]


def _fetch_json(session: requests.Session, url: str, max_pages: int, flags) -> tuple[list[dict], str] | None:
    data, flag = fetch_json_page(session, url, 1, flags)
    if data is None:
        return None
    products: dict[str, dict] = {}
    pages = int(to_float((data.get("pagination") or {}).get("pages_count")) or 1)
    page = 1
    while True:
        shown = displayed_cards(data, url)
        for p in data["products"]:
            if isinstance(p, dict) and (item := product_from_json(p, url)):
                merge_card(item, shown.get(item["id"].split("-")[0]))
                products.setdefault(item["id"], item)
        page += 1
        if page > min(pages, max_pages):
            break
        data, _ = fetch_json_page(session, url, page, (flag,))
        if data is None:
            raise FetchError(f"la page {page} des résultats n'a pas pu être lue")
    return list(products.values()), f"json:{flag}"


def _fetch_html(session: requests.Session, url: str, max_pages: int) -> list[dict]:
    products: dict[str, dict] = {}
    next_url, visited = with_params(url, resultsPerPage=RESULTS_PER_PAGE), set()
    while next_url and next_url not in visited and len(visited) < max_pages:
        visited.add(next_url)
        r = session.get(next_url, headers=HTML_HEADERS, timeout=TIMEOUT)
        if r.status_code != 200:
            hint = " : le site refuse la requête (protection anti-robot ?)" if r.status_code in (403, 429, 503) else ""
            raise FetchError(f"HTTP {r.status_code}{hint}")
        items, next_url = parse_html_listing(r.text, r.url)
        for item in items:
            products.setdefault(item["id"], item)
    return list(products.values())


def fetch_search(session: requests.Session, url: str, max_pages: int, hint: str | None = None) -> tuple[list[dict], str]:
    """Renvoie (produits, méthode). `hint` est la méthode qui a marché au passage précédent :
    elle est essayée en premier, ce qui évite des requêtes inutiles. Lève FetchError en cas d'échec."""
    if hint == "html":
        try:
            return _fetch_html(session, url, max_pages), "html"
        except FetchError:
            pass  # le site a peut-être changé : on retente la version JSON
    flags = AJAX_FLAGS
    if hint and hint.startswith("json:") and hint[5:] in AJAX_FLAGS:
        flags = (hint[5:],) + tuple(f for f in AJAX_FLAGS if f != hint[5:])
    result = _fetch_json(session, url, max_pages, flags)
    if result is not None:
        return result
    return _fetch_html(session, url, max_pages), "html"


# ------------------------------------------------------------------ logique principale

def new_entry(item: dict, today: str) -> dict:
    entry = {"name": item["name"], "price": item["price"], "url": item["url"],
             "first_seen": today, "history": [[today, item["price"]]]}
    if item.get("location"):
        entry["location"] = item["location"]
    return entry


def update_location(entry: dict, item: dict) -> None:
    if item.get("location"):
        entry["location"] = item["location"]


def is_automatic() -> bool:
    """Lancement automatique : planificateur GitHub, ou réveil cron-job.org (input « auto »)."""
    return (os.environ.get("GITHUB_EVENT_NAME") == "schedule"
            or (os.environ.get("AUTO_TRIGGER") or "").strip().lower() == "true")


def trigger_label(only: str | None) -> str:
    if only:
        return "lien seul"
    if is_automatic():
        return "auto"
    return "manuel" if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" else "local"


def print_test(name: str, items: list[dict], method: str | None, error: str | None, filters: dict) -> None:
    print(f"\n=== {name} ===")
    if error:
        print(f"ÉCHEC : {error}")
        return
    kept = [it for it in items if matches_filters(it["name"], filters) and matches_store(it.get("location"), filters)]
    print(f"Méthode : {method} · {len(items)} produit(s) lu(s), {len(kept)} gardé(s) par les filtres")
    for it in sorted(items, key=lambda x: (x["price"] is None, x["price"] or 0)):
        mark = "✓" if it in kept else "✗"
        print(f"  {mark} [{it['id']}] {fmt_eur(it['price']):>14}  {it['name']}  📍 {it.get('location') or '?'}")
        print(f"      {it['url']}")


def run(config: dict, test_mode: bool, only: str | None = None) -> None:
    state = load_json(STATE_FILE, {})
    searches_state = state.setdefault("searches", {})
    before = json.dumps(state, sort_keys=True, ensure_ascii=False)
    status = load_json(STATUS_FILE, {}) if not test_mode else {}
    status_searches = status.setdefault("searches", {})
    notify_removed = bool(config.get("notify_removed", False))
    max_pages = int(config.get("max_pages", 5))
    today = date.today().isoformat()
    started = time.time()
    trigger = trigger_label(only)
    outbox: list[dict] = []
    searches = config.get("searches", [])
    selected = [s for s in searches if not only or s["url"] == only]
    if only and not selected:
        print(f"Lien demandé introuvable dans watches.json : {only}", file=sys.stderr)
    run_ok = run_errors = 0

    def read(search: dict) -> tuple[list[dict], str | None, str | None]:
        hint = (searches_state.get(search["url"]) or {}).get("read_mode")
        try:
            items, method = fetch_search(make_session(), search["url"], max_pages, hint)
            return items, method, None
        except FetchError as e:
            return [], None, str(e)
        except requests.RequestException as e:
            return [], None, f"erreur réseau ({type(e).__name__})"

    # Tous les liens sont lus en même temps : la durée totale est celle du lien le plus lent.
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, max(1, len(selected)))) as pool:
        results = list(pool.map(read, selected))
    print(f"Lecture du site : {time.time() - started:.1f} s pour {len(selected)} lien(s)")

    for search, (items, method, error) in zip(selected, results):
        name, url = search["name"], search["url"]
        filters = search_filters(search)
        store_names = split_terms(search.get("stores"))

        s = searches_state.setdefault(url, {"initialized": False, "products": {},
                                            "failures": 0, "fail_alerted": False})
        known = s["products"]
        if method:
            s["read_mode"] = method

        if test_mode:
            if not error:
                find_locations(items, known, store_names)
            print_test(name, items, method, error, filters)
            continue

        s["name"] = name
        record = {"at": now_iso(), "trigger": trigger, "ok": False, "read": len(items), "kept": 0,
                  "new": 0, "price": 0, "removed": 0, "event": None, "error": None}

        # Une liste vide alors qu'il y avait des produits ressemble plus à un blocage
        # qu'à une vraie disparition : on ne touche pas à l'état enregistré.
        if error is None and not items and known:
            error = ("aucun produit trouvé alors qu'il y en avait au passage précédent "
                     "(page bloquée ou structure modifiée ?)")

        if error:
            run_errors += 1
            record["error"] = error
            s["failures"] = min(s["failures"] + 1, FAIL_ALERT_THRESHOLD)
            print(f"[{name}] échec : {error}", file=sys.stderr)
            if s["failures"] >= FAIL_ALERT_THRESHOLD and not s["fail_alerted"]:
                s["fail_alerted"] = True
                outbox.append({
                    "text": (f"⚠️ <b>Problème de surveillance</b> · {esc(name)}\n\n{esc(error)}\n\n"
                             "Le script continue d'essayer et te préviendra quand ça remarche."),
                    "link": url, "button": "Ouvrir la recherche"})
            add_status(status_searches, url, name, record)
            continue

        run_ok += 1
        if s["fail_alerted"]:
            outbox.append({"text": f"✅ <b>Surveillance rétablie</b> · {esc(name)}"})
        s["failures"], s["fail_alerted"] = 0, False

        raw_ids = {item["id"] for item in items}
        read_count = len(items)
        # Le site renvoie aussi des modèles proches : filtres par titre, puis par magasin.
        items = [item for item in items if matches_filters(item["name"], filters)]
        find_locations(items, known, store_names)
        s.pop("locations", None)
        items = [item for item in items if matches_store(item.get("location"), filters)]
        ignored = read_count - len(items)
        record["read"], record["kept"] = read_count, len(items)
        with_store = sum(1 for item in items if item.get("location"))
        print(f"[{name}] {read_count} produit(s) lu(s) ({method}), {ignored} ignoré(s) par les filtres, "
              f"magasin trouvé pour {with_store}/{len(items)}")

        current = {item["id"]: item for item in items}
        saved_filters = {**NO_FILTERS, **s.get("filters", {})}
        filters_changed = s["initialized"] and saved_filters != filters
        s["filters"] = filters

        # Premier passage, ou filtres modifiés : on recalcule la liste sans une alerte par produit.
        if not s["initialized"] or filters_changed:
            rebuilt = {}
            for pid, item in current.items():
                entry = known.get(pid) or new_entry(item, today)
                if item["price"] is not None and entry.get("price") != item["price"]:
                    entry["history"] = (entry.get("history", []) + [[today, item["price"]]])[-PRICE_HISTORY_LEN:]
                    entry["price"] = item["price"]
                update_location(entry, item)
                rebuilt[pid] = entry
            s["products"] = rebuilt
            record["event"] = "filtres" if filters_changed else "démarrage"
            title = "🔧 <b>Filtres mis à jour</b>" if filters_changed else "✅ <b>Surveillance démarrée</b>"
            s["initialized"] = True
            prices = [i["price"] for i in items if i["price"] is not None]
            text = f"{title} · {esc(name)}\n\n{len(items)} produit(s) correspondant(s)"
            if prices:
                text += f", le moins cher à {fmt_eur(min(prices))}"
            text += "."
            if ignored:
                text += f"\n{ignored} annonce(s) ignorée(s) par tes filtres."
            if not read_count:
                text += ("\nSi cette page affiche des produits dans ton navigateur, "
                         "ce type de lien n’est peut-être pas pris en charge.")
            outbox.append({"text": text, "link": url, "button": "Ouvrir la recherche"})
            add_status(status_searches, url, name, {**record, "ok": True})
            continue

        for pid, item in current.items():
            old = known.get(pid)
            if old is None:
                known[pid] = new_entry(item, today)
                record["new"] += 1
                outbox.append({"text": msg_new(name, item), "photo": item["image"], "link": item["url"]})
                continue
            update_location(old, item)
            if item["price"] is not None:
                if old.get("price") is not None and abs(item["price"] - old["price"]) >= 0.01:
                    record["price"] += 1
                    outbox.append({"text": msg_price(name, item, old["price"]),
                                   "photo": item["image"], "link": item["url"]})
                    old["history"] = (old.get("history", []) + [[today, item["price"]]])[-PRICE_HISTORY_LEN:]
                old["price"] = item["price"]
            if item["name"]:
                old["name"] = item["name"]
            if item["url"]:
                old["url"] = item["url"]

        for pid in [p for p in known if p not in current]:
            gone = known.pop(pid)
            # Toujours en ligne mais écarté par un filtre : on l'oublie sans alerte.
            if pid in raw_ids:
                continue
            record["removed"] += 1
            if notify_removed:
                outbox.append({"text": msg_removed(name, gone)})
        add_status(status_searches, url, name, {**record, "ok": True})

    if test_mode:
        return

    # Oublie les recherches retirées de watches.json.
    wanted = {s["url"] for s in searches}
    for container in (searches_state, status_searches):
        for key in [k for k in container if k not in wanted]:
            del container[key]

    # Garde le dépôt actif aux yeux de GitHub (les tâches planifiées des dépôts
    # publics peuvent être mises en pause après une longue période sans activité).
    heartbeat = state.get("heartbeat")
    if not heartbeat or days_since(heartbeat) >= HEARTBEAT_DAYS:
        state["heartbeat"] = today

    if len(outbox) > MAX_MESSAGES_PER_RUN:
        rest = len(outbox) - (MAX_MESSAGES_PER_RUN - 1)
        outbox = outbox[:MAX_MESSAGES_PER_RUN - 1] + [
            {"text": f"ℹ️ … et {rest} autre(s) changement(s). Ouvre la recherche pour tout voir."}]

    if json.dumps(state, sort_keys=True, ensure_ascii=False) != before:
        write_json(STATE_FILE, state)

    status["updated_at"] = now_iso()
    status["interval_minutes"] = int(config.get("interval_minutes") or INTERVAL_MINUTES)
    status["quiet_hours"] = config.get("quiet_hours", DEFAULT_QUIET_HOURS)
    only_name = next((s["name"] for s in selected), only) if only else None
    status["runs"] = (status.get("runs", []) + [{
        "at": status["updated_at"], "trigger": trigger, "only": only_name,
        "ok": run_ok, "errors": run_errors, "duration": round(time.time() - started, 1)}])[-STATUS_GLOBAL_RUNS:]
    write_json(STATUS_FILE, status)

    for index, message in enumerate(outbox):
        if index:
            time.sleep(1)  # Telegram limite à environ un message par seconde par conversation
        notify(message["text"], message.get("photo"), message.get("link"),
               message.get("button", "Voir le produit"))


def add_status(status_searches: dict, url: str, name: str, record: dict) -> None:
    entry = status_searches.setdefault(url, {"runs": []})
    entry["name"] = name
    entry["runs"] = (entry.get("runs", []) + [record])[-STATUS_RUNS_PER_SEARCH:]


# ------------------------------------------------------------------ diagnostic

def print_cards(page_html: str, page_url: str) -> None:
    """Affiche les deux premières vignettes : texte ligne par ligne et structure HTML compacte."""
    soup = BeautifulSoup(page_html, "html.parser")
    scope = soup.select_one("#js-product-list") or soup.select_one("#products") or soup
    seen = []
    for el in scope.select("[data-id-product]"):
        if el.get("data-id-product") in seen:
            continue
        seen.append(el.get("data-id-product"))
        lines = [line for line in el.get_text("\n", strip=True).splitlines() if line.strip()]
        print(f"\n  Vignette affichée (produit {el.get('data-id-product')}) :")
        for i, line in enumerate(lines[:15], 1):
            print(f"    ligne {i} : {line[:100]}")
        for tag in el.find_all(True):
            for attr in [a for a in list(tag.attrs) if a not in ("class", "id") and not a.startswith("data-")]:
                del tag[attr]
            if tag.name in ("svg", "path", "script", "style"):
                tag.decompose()
        compact = re.sub(r"\s+", " ", str(el))
        print(f"    structure : {compact[:1500]}")
        cards, _ = parse_html_listing(str(el), page_url)
        print(f"    magasin trouvé : {(cards[0].get('location') if cards else None) or 'aucun'}")
        if len(seen) >= 2:
            break


def inspect(config: dict, only: str | None = None) -> None:
    """Affiche ce que le script lit vraiment, pour adapter la lecture du site. N'enregistre rien."""
    session = make_session()
    for search in [s for s in config.get("searches", []) if not only or s["url"] == only]:
        store_names = split_terms(search.get("stores"))
        print(f"\n================ {search['name']} ================\n{search['url']}")
        data, flag = fetch_json_page(session, search["url"], 1, AJAX_FLAGS)
        if data is not None:
            products = data["products"]
            print(f"Version JSON lue (paramètre {flag}) : {len(products)} produit(s) sur la page 1")
            rendered = data.get("rendered_products") if isinstance(data.get("rendered_products"), str) else ""
            print(f"Liste affichée incluse dans la réponse : {'oui' if rendered.strip() else 'non'}")
            if rendered.strip():
                print_cards(rendered, search["url"])
            shown = displayed_cards(data, search["url"])
            for p in products[:2]:
                if not isinstance(p, dict):
                    continue
                item = product_from_json(p, search["url"]) or {}
                merge_card(item, shown.get(str(item.get("id", "")).split("-")[0]))
                if not item.get("location"):
                    item["location"] = location_from_text(item.get("context", ""), store_names)
                print(f"\n- {item.get('name')} · {fmt_eur(item.get('price'))}")
                print(f"  champs disponibles : {', '.join(sorted(p.keys()))}")
                for key in ("features", "grouped_features"):
                    if p.get(key):
                        print(f"  {key} : {json.dumps(p[key], ensure_ascii=False)[:600]}")
                for key, value in p.items():
                    if isinstance(value, str) and STORE_LABEL_RE.search(key):
                        print(f"  {key} = {value[:120]}")
                print(f"  magasin trouvé dans la liste : {item.get('location') or 'aucun'}")
        else:
            r = session.get(search["url"], headers=HTML_HEADERS, timeout=TIMEOUT)
            items, _ = parse_html_listing(r.text, r.url)
            print(f"Version JSON indisponible ; page HTML : HTTP {r.status_code}, {len(items)} produit(s)")
            print_cards(r.text, r.url)
        time.sleep(PAUSE)


def dump_responses(config: dict) -> None:
    """Enregistre les réponses brutes du site pour comprendre un problème de lecture."""
    DEBUG_DIR.mkdir(exist_ok=True)
    session = make_session()
    for i, search in enumerate(config.get("searches", []), 1):
        targets = [("page", search["url"], HTML_HEADERS)]
        targets += [(flag, with_params(search["url"], **{flag: 1}), JSON_HEADERS) for flag in AJAX_FLAGS]
        for label, target, headers in targets:
            time.sleep(PAUSE)
            try:
                r = session.get(target, headers=headers, timeout=TIMEOUT)
                body = (f"URL : {target}\nHTTP {r.status_code}\n"
                        f"Content-Type : {r.headers.get('Content-Type')}\n\n{r.text}")
            except requests.RequestException as e:
                body = f"URL : {target}\nErreur : {e}"
            path = DEBUG_DIR / f"recherche{i}_{label}.txt"
            path.write_text(body, encoding="utf-8")
            print(f"{path.name} : {body.splitlines()[1]}")


# ------------------------------------------------------------------ pause nocturne et démarrage

def _minutes(hhmm: str) -> int:
    hours, _, minutes = str(hhmm).partition(":")
    return int(hours) * 60 + int(minutes or 0)


def in_quiet_hours(config: dict, now: datetime | None = None) -> bool:
    quiet = config.get("quiet_hours", DEFAULT_QUIET_HOURS)
    if not quiet:
        return False
    zone = ZoneInfo(quiet.get("timezone") or DEFAULT_QUIET_HOURS["timezone"])
    local = (now or datetime.now(timezone.utc)).astimezone(zone)
    start = _minutes(quiet.get("start", DEFAULT_QUIET_HOURS["start"]))
    end = _minutes(quiet.get("end", DEFAULT_QUIET_HOURS["end"]))
    current = local.hour * 60 + local.minute
    if start == end:
        return False
    if start < end:
        return start <= current < end
    return current >= start or current < end  # créneau à cheval sur minuit (ex. 22:00 → 07:00)


def main() -> None:
    parser = argparse.ArgumentParser(description="Surveillance de recherches avec alertes Telegram.")
    parser.add_argument("--test", action="store_true",
                        help="affiche les produits trouvés, sans rien enregistrer ni envoyer")
    parser.add_argument("--inspect", action="store_true",
                        help="diagnostic détaillé de la lecture du site, sans rien enregistrer")
    parser.add_argument("--dump", action="store_true",
                        help="enregistre les réponses brutes du site dans debug/ pour diagnostic")
    args = parser.parse_args()

    config = load_json(WATCHES_FILE, None)
    if not config or not config.get("searches"):
        sys.exit("watches.json est introuvable ou ne contient aucune recherche.")
    only = (os.environ.get("ONLY_SEARCH") or "").strip() or None
    if args.dump:
        dump_responses(config)
    elif args.inspect:
        inspect(config, only)
    else:
        # Seuls les lancements automatiques sont mis en pause la nuit.
        if not args.test and is_automatic() and in_quiet_hours(config):
            print("Pause nocturne : aucune vérification sur ce créneau.")
            return
        run(config, test_mode=args.test, only=only)


if __name__ == "__main__":
    main()

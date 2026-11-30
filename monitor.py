#!/usr/bin/env python3
"""
Surveillance de recherches Cash Converters (site PrestaShop) avec alertes Telegram.

Pour chaque lien de watches.json : nouveaux produits, changements de prix et, en option,
produits retirés. Filtres facultatifs par titre (mots obligatoires / exclus) et par magasin.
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
TIMEOUT = 30                # secondes par requête
PAUSE = 2                   # secondes entre deux requêtes vers le site
RESULTS_PER_PAGE = 48       # demandé au site, ignoré s'il ne l'accepte pas
FAIL_ALERT_THRESHOLD = 3    # échecs consécutifs avant une alerte Telegram
HEARTBEAT_DAYS = 30         # écrit une date dans state.json au moins une fois par mois
MAX_MESSAGES_PER_RUN = 10   # au-delà, les changements restants sont résumés
PRICE_HISTORY_LEN = 20      # nombre de prix gardés par produit
STATUS_RUNS_PER_SEARCH = 30 # passages gardés dans l'historique de chaque lien
STATUS_GLOBAL_RUNS = 50     # passages gardés dans l'historique général
INTERVAL_MINUTES = 15       # fréquence des passages automatiques (pour l'app)
MAX_LOCATION_FETCH = 25     # pages produit lues au plus par lien et par passage pour trouver le magasin
LOCATION_BACKFILL = 5       # dont, au plus, pour des produits déjà connus
LOCATION_RETRY_DAYS = 7     # délai avant de rechercher à nouveau un magasin introuvable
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

def clean_location(value) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip(" :-–|.")
    text = re.sub(r"^cash\s*converters\s*", "", text, flags=re.I).strip()
    return text[:60] or None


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


def location_from_product_page(page_html: str, store_names: list[str]) -> str | None:
    soup = BeautifulSoup(page_html, "html.parser")
    holder = soup.select_one("[data-product]")
    if holder is not None:
        try:
            data = json.loads(holder.get("data-product") or "{}")
            location = location_from_features(data.get("features")) or location_from_features(data.get("grouped_features"))
            if location:
                return location
        except (ValueError, AttributeError):
            pass
    for label in soup.select("dt, th, .name, .label"):
        if STORE_LABEL_RE.search(label.get_text(" ", strip=True)):
            value = label.find_next_sibling(["dd", "td"]) or label.find_next_sibling()
            location = clean_location(value.get_text(" ", strip=True)) if value is not None else None
            if location:
                return location
    scope = soup.select_one("#main") or soup.select_one("main") or soup.select_one("#content") or soup.body or soup
    for noise in scope.select("header, footer, nav, script, style, noscript"):
        noise.decompose()
    return location_from_text(scope.get_text("\n", strip=True), store_names)


def find_locations(session: requests.Session, items: list[dict], known: dict, cache: dict,
                   store_names: list[str], today: str) -> int:
    """Complète item["location"] ; ouvre la page produit si la liste ne suffit pas.
    `cache` mémorise le magasin (ou son absence) de chaque annonce déjà examinée, même écartée
    par un filtre, pour ne pas rouvrir sa page à chaque passage. Renvoie le nombre de pages lues."""
    fetched = backfilled = 0
    pending = []
    for item in items:
        old = known.get(item["id"]) or {}
        cached = cache.get(item["id"]) or {}
        if not item.get("location"):
            item["location"] = (old.get("location") or cached.get("location")
                                or location_from_text(item.get("context", ""), store_names))
        if item.get("location"):
            cache[item["id"]] = {"location": item["location"], "checked": cached.get("checked") or today}
            continue
        if not valid_http(item.get("url")):
            continue
        last_check = cached.get("checked") or old.get("location_checked")
        if days_since(last_check) < LOCATION_RETRY_DAYS:
            continue
        pending.append((0 if not (old or cached) else 1, item))  # les nouveaux produits d'abord
    for is_known, item in sorted(pending, key=lambda x: x[0]):
        if fetched >= MAX_LOCATION_FETCH or (is_known and backfilled >= LOCATION_BACKFILL):
            continue
        if fetched:
            time.sleep(PAUSE)
        fetched += 1
        backfilled += is_known
        try:
            r = session.get(item["url"], headers=HTML_HEADERS, timeout=TIMEOUT)
            if r.status_code == 200:
                item["location"] = location_from_product_page(r.text, store_names)
        except requests.RequestException:
            pass
        item["location_checked"] = today
        cache[item["id"]] = {"location": item.get("location"), "checked": today}
    return fetched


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
    time.sleep(1)  # Telegram limite à environ un message par seconde par conversation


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
        "name": str(p.get("name") or "").strip(),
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
        store_el = el.select_one("[class*='store'], [class*='magasin'], [class*='shop-name'], [class*='location']")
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


def fetch_search(session: requests.Session, url: str, max_pages: int) -> tuple[list[dict], str]:
    """Renvoie (produits, méthode). Lève FetchError si la lecture est incomplète."""
    products: dict[str, dict] = {}

    # 1) Version JSON : plus fiable, ne dépend pas du design du site.
    data, flag = fetch_json_page(session, url, 1, AJAX_FLAGS)
    if data is not None:
        pages = int(to_float((data.get("pagination") or {}).get("pages_count")) or 1)
        page = 1
        while True:
            for p in data["products"]:
                if isinstance(p, dict) and (item := product_from_json(p, url)):
                    products.setdefault(item["id"], item)
            page += 1
            if page > min(pages, max_pages):
                break
            time.sleep(PAUSE)
            data, _ = fetch_json_page(session, url, page, (flag,))
            if data is None:
                raise FetchError(f"la page {page} des résultats n'a pas pu être lue")
        return list(products.values()), "json"

    # 2) Sinon, lecture de la page HTML.
    next_url, visited = with_params(url, resultsPerPage=RESULTS_PER_PAGE), set()
    while next_url and next_url not in visited and len(visited) < max_pages:
        if visited:
            time.sleep(PAUSE)
        visited.add(next_url)
        r = session.get(next_url, headers=HTML_HEADERS, timeout=TIMEOUT)
        if r.status_code != 200:
            hint = " : le site refuse la requête (protection anti-robot ?)" if r.status_code in (403, 429, 503) else ""
            raise FetchError(f"HTTP {r.status_code}{hint}")
        items, next_url = parse_html_listing(r.text, r.url)
        for item in items:
            products.setdefault(item["id"], item)
    return list(products.values()), "html"


# ------------------------------------------------------------------ logique principale

def new_entry(item: dict, today: str) -> dict:
    entry = {"name": item["name"], "price": item["price"], "url": item["url"],
             "first_seen": today, "history": [[today, item["price"]]]}
    if item.get("location"):
        entry["location"] = item["location"]
    if item.get("location_checked"):
        entry["location_checked"] = item["location_checked"]
    return entry


def update_location(entry: dict, item: dict) -> None:
    if item.get("location"):
        entry["location"] = item["location"]
    if item.get("location_checked"):
        entry["location_checked"] = item["location_checked"]


def trigger_label(only: str | None) -> str:
    if only:
        return "lien seul"
    event = os.environ.get("GITHUB_EVENT_NAME")
    return {"schedule": "auto", "workflow_dispatch": "manuel"}.get(event, "local")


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
    session = make_session()
    outbox: list[dict] = []
    searches = config.get("searches", [])
    selected = [s for s in searches if not only or s["url"] == only]
    if only and not selected:
        print(f"Lien demandé introuvable dans watches.json : {only}", file=sys.stderr)
    run_ok = run_errors = 0

    for index, search in enumerate(selected):
        name, url = search["name"], search["url"]
        filters = search_filters(search)
        store_names = split_terms(search.get("stores"))
        if index:
            time.sleep(PAUSE)
        try:
            items, method = fetch_search(session, url, max_pages)
            error = None
        except FetchError as e:
            items, method, error = [], None, str(e)
        except requests.RequestException as e:
            items, method, error = [], None, f"erreur réseau ({type(e).__name__})"

        s = searches_state.setdefault(url, {"initialized": False, "products": {},
                                            "failures": 0, "fail_alerted": False})
        known = s["products"]

        if test_mode:
            if not error:
                find_locations(session, [i for i in items if matches_filters(i["name"], filters)],
                               known, dict(s.get("locations", {})), store_names, today)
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
        cache = s.setdefault("locations", {})
        fetched = find_locations(session, items, known, cache, store_names, today)
        s["locations"] = {pid: v for pid, v in cache.items() if pid in raw_ids}
        items = [item for item in items if matches_store(item.get("location"), filters)]
        ignored = read_count - len(items)
        record["read"], record["kept"] = read_count, len(items)
        print(f"[{name}] {read_count} produit(s) lu(s) ({method}), {ignored} ignoré(s) par les filtres, "
              f"{fetched} page(s) produit ouverte(s) pour le magasin")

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
    status["interval_minutes"] = INTERVAL_MINUTES
    status["quiet_hours"] = config.get("quiet_hours", DEFAULT_QUIET_HOURS)
    only_name = next((s["name"] for s in selected), only) if only else None
    status["runs"] = (status.get("runs", []) + [{
        "at": status["updated_at"], "trigger": trigger, "only": only_name,
        "ok": run_ok, "errors": run_errors, "duration": round(time.time() - started, 1)}])[-STATUS_GLOBAL_RUNS:]
    write_json(STATUS_FILE, status)

    for message in outbox:
        notify(message["text"], message.get("photo"), message.get("link"),
               message.get("button", "Voir le produit"))


def add_status(status_searches: dict, url: str, name: str, record: dict) -> None:
    entry = status_searches.setdefault(url, {"runs": []})
    entry["name"] = name
    entry["runs"] = (entry.get("runs", []) + [record])[-STATUS_RUNS_PER_SEARCH:]


# ------------------------------------------------------------------ diagnostic

def inspect(config: dict, only: str | None = None) -> None:
    """Affiche ce que le script lit vraiment, pour adapter la lecture du site. N'enregistre rien."""
    session = make_session()
    for search in [s for s in config.get("searches", []) if not only or s["url"] == only]:
        store_names = split_terms(search.get("stores"))
        print(f"\n================ {search['name']} ================\n{search['url']}")
        data, flag = fetch_json_page(session, search["url"], 1, AJAX_FLAGS)
        first_url = None
        if data is not None:
            products = data["products"]
            print(f"Version JSON lue (paramètre {flag}) : {len(products)} produit(s) sur la page 1")
            for p in products[:2]:
                if not isinstance(p, dict):
                    continue
                item = product_from_json(p, search["url"]) or {}
                first_url = first_url or item.get("url")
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
            for item in items[:2]:
                first_url = first_url or item.get("url")
                print(f"\n- {item['name']} · {fmt_eur(item['price'])}")
                print(f"  texte de la vignette : {item['context'][:300]!r}")
                print(f"  magasin trouvé dans la liste : {item.get('location') or 'aucun'}")
        if valid_http(first_url):
            time.sleep(PAUSE)
            r = session.get(first_url, headers=HTML_HEADERS, timeout=TIMEOUT)
            soup = BeautifulSoup(r.text, "html.parser")
            print(f"\nPage produit : HTTP {r.status_code} · {first_url}")
            pairs = []
            for label in soup.select("dt, th"):
                value = label.find_next_sibling(["dd", "td"])
                if value is not None:
                    pairs.append(f"{label.get_text(' ', strip=True)} = {value.get_text(' ', strip=True)[:60]}")
            if pairs:
                print("  caractéristiques : " + " | ".join(pairs[:15]))
            lines = [line for line in soup.get_text("\n", strip=True).splitlines()
                     if STORE_LABEL_RE.search(line) and len(line) < 120]
            if lines:
                print("  lignes qui parlent de magasin : " + " | ".join(lines[:10]))
            print(f"  magasin trouvé sur la page produit : {location_from_product_page(r.text, store_names) or 'aucun'}")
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
        if not args.test and os.environ.get("GITHUB_EVENT_NAME") == "schedule" and in_quiet_hours(config):
            print("Pause nocturne : aucune vérification sur ce créneau.")
            return
        run(config, test_mode=args.test, only=only)


if __name__ == "__main__":
    main()

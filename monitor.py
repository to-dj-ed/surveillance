#!/usr/bin/env python3
"""
Surveillance de recherches Cash Converters (site PrestaShop) avec alertes Telegram.

Détecte les nouveaux produits et les changements de prix (et, en option, les
produits retirés) pour chaque recherche listée dans watches.json.

  python monitor.py          exécution normale (celle de GitHub Actions)
  python monitor.py --test   affiche ce que le script trouve, sans rien enregistrer ni envoyer
  python monitor.py --dump   enregistre les réponses brutes du site dans debug/ pour diagnostic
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
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
WATCHES_FILE = ROOT / "watches.json"
STATE_FILE = ROOT / "state.json"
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
AJAX_FLAGS = ("from-xhr", "ajax")


class FetchError(Exception):
    """La page n'a pas pu être récupérée ou lue."""


# ------------------------------------------------------------------ utilitaires

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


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


# ------------------------------------------------------------------ filtres par titre

NO_FILTERS = {"include": [], "exclude": []}


def normalize_text(text) -> str:
    """« Galaxy Watch9 44mm » → « galaxy watch 9 44 mm », entouré d'espaces pour comparer des mots entiers."""
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return f" {s} "


def search_filters(search: dict) -> dict:
    """Mots obligatoires et mots exclus d'un lien (liste ou texte séparé par des virgules)."""
    def clean(values) -> list[str]:
        if isinstance(values, str):
            values = values.split(",")
        if not isinstance(values, list):
            return []
        terms = {v.strip().lower() for v in values if isinstance(v, str) and normalize_text(v).strip()}
        return sorted(terms)
    return {"include": clean(search.get("include")), "exclude": clean(search.get("exclude"))}


def matches_filters(name: str, filters: dict) -> bool:
    text = normalize_text(name)
    if any(normalize_text(term) not in text for term in filters["include"]):
        return False
    return not any(normalize_text(term) in text for term in filters["exclude"])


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


def msg_new(search_name: str, item: dict) -> str:
    return (f"🆕 <b>Nouveau produit</b> · {esc(search_name)}\n\n"
            f"{esc(item['name']) or 'Produit sans nom'}\n"
            f"💶 <b>{fmt_eur(item['price'])}</b>")


def msg_price(search_name: str, item: dict, old_price: float) -> str:
    diff = item["price"] - old_price
    icon, label = ("📉", "Baisse de prix") if diff < 0 else ("📈", "Hausse de prix")
    return (f"{icon} <b>{label}</b> · {esc(search_name)}\n\n"
            f"{esc(item['name'])}\n"
            f"<s>{fmt_eur(old_price)}</s> → <b>{fmt_eur(item['price'])}</b> ({fmt_diff(diff)})")


def msg_removed(search_name: str, entry: dict) -> str:
    return (f"❌ <b>Plus en ligne</b> (vendu ?) · {esc(search_name)}\n\n"
            f"{esc(entry.get('name'))}\nDernier prix : {fmt_eur(entry.get('price'))}")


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
    return {
        "id": pid,
        "name": str(p.get("name") or "").strip(),
        "price": price,
        "url": urljoin(base_url, link) if link else "",
        "image": valid_http(image),
    }


def fetch_json_page(session: requests.Session, url: str, page: int, flags) -> tuple[dict | None, str | None]:
    """Demande la version JSON de la liste (fonctionnalité standard de PrestaShop)."""
    headers = {"Accept": "application/json, text/javascript, */*; q=0.01",
               "X-Requested-With": "XMLHttpRequest"}
    for flag in flags:
        r = session.get(with_params(url, page=page, resultsPerPage=RESULTS_PER_PAGE, **{flag: 1}),
                        headers=headers, timeout=TIMEOUT)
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
        items.append({
            "id": pid,
            "name": title.get_text(" ", strip=True) if title is not None else "",
            "price": price,
            "url": urljoin(page_url, link["href"]) if link is not None else "",
            "image": image,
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
        r = session.get(next_url, headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                        timeout=TIMEOUT)
        if r.status_code != 200:
            hint = " : le site refuse la requête (protection anti-robot ?)" if r.status_code in (403, 429, 503) else ""
            raise FetchError(f"HTTP {r.status_code}{hint}")
        items, next_url = parse_html_listing(r.text, r.url)
        for item in items:
            products.setdefault(item["id"], item)
    return list(products.values()), "html"


# ------------------------------------------------------------------ logique principale

def new_entry(item: dict, today: str) -> dict:
    return {"name": item["name"], "price": item["price"], "url": item["url"],
            "first_seen": today, "history": [[today, item["price"]]]}


def print_test(name: str, items: list[dict], method: str | None, error: str | None,
               filters: dict = NO_FILTERS) -> None:
    print(f"\n=== {name} ===")
    if error:
        print(f"ÉCHEC : {error}")
        print("Lance « python monitor.py --dump » et envoie-moi le contenu du dossier debug/.")
        return
    kept = [it for it in items if matches_filters(it["name"], filters)]
    print(f"Méthode : {method} · {len(items)} produit(s) lu(s), {len(kept)} gardé(s) par les filtres")
    if filters["include"] or filters["exclude"]:
        print(f"Mots obligatoires : {', '.join(filters['include']) or 'aucun'} · "
              f"mots exclus : {', '.join(filters['exclude']) or 'aucun'}")
    for it in sorted(items, key=lambda x: (x["price"] is None, x["price"] or 0)):
        mark = "✓" if it in kept else "✗"
        print(f"  {mark} [{it['id']}] {fmt_eur(it['price']):>14}  {it['name']}")
        print(f"      {it['url']}")
    if not items:
        print("Aucun produit détecté. Si la page en affiche dans ton navigateur, "
              "lance « python monitor.py --dump » et envoie-moi le contenu du dossier debug/.")


def run(config: dict, test_mode: bool) -> None:
    state = load_json(STATE_FILE, {})
    searches_state = state.setdefault("searches", {})
    before = json.dumps(state, sort_keys=True, ensure_ascii=False)
    notify_removed = bool(config.get("notify_removed", False))
    max_pages = int(config.get("max_pages", 5))
    today = date.today().isoformat()
    session = make_session()
    outbox: list[dict] = []
    searches = config.get("searches", [])

    for index, search in enumerate(searches):
        name, url = search["name"], search["url"]
        filters = search_filters(search)
        if index:
            time.sleep(PAUSE)
        try:
            items, method = fetch_search(session, url, max_pages)
            error = None
        except FetchError as e:
            items, method, error = [], None, str(e)
        except requests.RequestException as e:
            items, method, error = [], None, f"erreur réseau ({type(e).__name__})"

        if test_mode:
            print_test(name, items, method, error, filters)
            continue

        s = searches_state.setdefault(url, {"initialized": False, "products": {},
                                            "failures": 0, "fail_alerted": False})
        s["name"] = name
        known = s["products"]

        # Une liste vide alors qu'il y avait des produits ressemble plus à un blocage
        # qu'à une vraie disparition : on ne touche pas à l'état enregistré.
        if error is None and not items and known:
            error = ("aucun produit trouvé alors qu'il y en avait au passage précédent "
                     "(page bloquée ou structure modifiée ?)")

        if error:
            s["failures"] = min(s["failures"] + 1, FAIL_ALERT_THRESHOLD)
            print(f"[{name}] échec : {error}", file=sys.stderr)
            if s["failures"] >= FAIL_ALERT_THRESHOLD and not s["fail_alerted"]:
                s["fail_alerted"] = True
                outbox.append({
                    "text": (f"⚠️ <b>Problème de surveillance</b> · {esc(name)}\n\n{esc(error)}\n\n"
                             "Le script continue d'essayer et te préviendra quand ça remarche."),
                    "link": url, "button": "Ouvrir la recherche"})
            continue

        if s["fail_alerted"]:
            outbox.append({"text": f"✅ <b>Surveillance rétablie</b> · {esc(name)}"})
        s["failures"], s["fail_alerted"] = 0, False
        # Le site renvoie aussi des modèles proches : on ne garde que les titres qui passent les filtres.
        read_count = len(items)
        items = [item for item in items if matches_filters(item["name"], filters)]
        ignored = read_count - len(items)
        print(f"[{name}] {read_count} produit(s) lu(s) ({method}), {ignored} ignoré(s) par les filtres")

        current = {item["id"]: item for item in items}
        filters_changed = s["initialized"] and s.get("filters", NO_FILTERS) != filters
        s["filters"] = filters

        # Premier passage, ou filtres modifiés : on recalcule la liste sans une alerte par produit.
        if not s["initialized"] or filters_changed:
            rebuilt = {}
            for pid, item in current.items():
                entry = known.get(pid) or new_entry(item, today)
                if item["price"] is not None and entry.get("price") != item["price"]:
                    entry["history"] = (entry.get("history", []) + [[today, item["price"]]])[-PRICE_HISTORY_LEN:]
                    entry["price"] = item["price"]
                rebuilt[pid] = entry
            s["products"] = rebuilt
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
            continue

        for pid, item in current.items():
            old = known.get(pid)
            if old is None:
                known[pid] = new_entry(item, today)
                outbox.append({"text": msg_new(name, item), "photo": item["image"], "link": item["url"]})
                continue
            if item["price"] is not None:
                if old.get("price") is not None and abs(item["price"] - old["price"]) >= 0.01:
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
            if notify_removed:
                outbox.append({"text": msg_removed(name, gone)})

    if test_mode:
        return

    # Oublie les recherches retirées de watches.json.
    wanted = {s["url"] for s in searches}
    for key in [k for k in searches_state if k not in wanted]:
        del searches_state[key]

    # Garde le dépôt actif aux yeux de GitHub (les tâches planifiées des dépôts
    # publics peuvent être mises en pause après une longue période sans activité).
    heartbeat = state.get("heartbeat")
    if not heartbeat or (date.today() - date.fromisoformat(heartbeat)).days >= HEARTBEAT_DAYS:
        state["heartbeat"] = today

    if len(outbox) > MAX_MESSAGES_PER_RUN:
        rest = len(outbox) - (MAX_MESSAGES_PER_RUN - 1)
        outbox = outbox[:MAX_MESSAGES_PER_RUN - 1] + [
            {"text": f"ℹ️ … et {rest} autre(s) changement(s). Ouvre la recherche pour tout voir."}]

    if json.dumps(state, sort_keys=True, ensure_ascii=False) != before:
        STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                              encoding="utf-8")

    for message in outbox:
        notify(message["text"], message.get("photo"), message.get("link"),
               message.get("button", "Voir le produit"))


def dump_responses(config: dict) -> None:
    """Enregistre les réponses brutes du site pour comprendre un problème de lecture."""
    DEBUG_DIR.mkdir(exist_ok=True)
    session = make_session()
    html_headers = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    json_headers = {"Accept": "application/json, text/javascript, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest"}
    for i, search in enumerate(config.get("searches", []), 1):
        targets = [("page", search["url"], html_headers)]
        targets += [(flag, with_params(search["url"], **{flag: 1}), json_headers) for flag in AJAX_FLAGS]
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Surveillance de recherches avec alertes Telegram.")
    parser.add_argument("--test", action="store_true",
                        help="affiche les produits trouvés, sans rien enregistrer ni envoyer")
    parser.add_argument("--dump", action="store_true",
                        help="enregistre les réponses brutes du site dans debug/ pour diagnostic")
    args = parser.parse_args()

    config = load_json(WATCHES_FILE, None)
    if not config or not config.get("searches"):
        sys.exit("watches.json est introuvable ou ne contient aucune recherche.")
    if args.dump:
        dump_responses(config)
    else:
        run(config, test_mode=args.test)


if __name__ == "__main__":
    main()

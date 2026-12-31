#!/usr/bin/env python3
"""
Chiptuning-Datenbank Scraper (GP-Tuning Partnerdaten)
=====================================================

Liest die PKW-Chiptuning-Datenbank von https://www.gp-tuning.at aus
(Marke -> Modell -> Baujahr/Generation -> Motor -> Stufe 1/2 Werte)
und erzeugt daraus statische JS-Datendateien fuer chiptuning.html:

    data/chiptuning/brands.js           -> Markenliste (klein, sofort geladen)
    data/chiptuning/brands/<slug>.js    -> komplette Daten je Marke (lazy geladen)

JS statt JSON, damit die Seite auch per file:// (ohne Webserver) funktioniert.

Eigenschaften:
  * Respektiert den Crawl-delay aus robots.txt (Standard 10 s pro Request).
  * Jede geladene Seite wird in .cache/gp-tuning/ gespeichert -> der Lauf kann
    jederzeit abgebrochen und spaeter fortgesetzt werden (bereits geladene
    Seiten werden nicht erneut abgefragt).
  * Nach jeder fertigen Marke werden die Datendateien neu geschrieben, d. h.
    die Webseite zeigt die Daten schrittweise an, waehrend der Lauf weiterlaeuft.

Verwendung:
    python scripts/scrape_chiptuning.py                 # alle Marken
    python scripts/scrape_chiptuning.py --brands audi bmw
    python scripts/scrape_chiptuning.py --build-only    # nur aus Cache exportieren
    python scripts/scrape_chiptuning.py --refresh       # Cache ignorieren (Update)
"""

import argparse
import hashlib
import html
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

BASE = "https://www.gp-tuning.at"
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CACHE_DIR = os.path.join(ROOT, ".cache", "gp-tuning")
OUT_DIR = os.path.join(ROOT, "data", "chiptuning")
OUT_BRANDS_DIR = os.path.join(OUT_DIR, "brands")

# Reihenfolge: in Oesterreich haeufige Marken zuerst, damit die wichtigsten
# Daten moeglichst frueh verfuegbar sind. Alle uebrigen folgen alphabetisch.
PRIORITY = [
    "volkswagen", "audi", "bmw", "mercedes", "skoda", "seat", "cupra", "opel",
    "ford", "renault", "peugeot", "toyota", "hyundai", "kia", "fiat", "citroen",
    "dacia", "mazda", "volvo", "nissan", "porsche", "mini", "land-rover",
    "suzuki", "mitsubishi", "jeep", "alfa-romeo", "honda", "subaru", "ds",
    "jaguar", "lexus", "iveco", "ssangyong", "mg",
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; NoetstallerPartnerSync/1.0; +https://notstaller.vercel.app/)",
    "Accept-Language": "de-AT,de;q=0.9",
}

_tls = threading.local()
_stats_lock = threading.Lock()
_stats = {"net": 0, "cache": 0}


def get_session():
    s = getattr(_tls, "session", None)
    if s is None:
        s = requests.Session()
        s.headers.update(HEADERS)
        _tls.session = s
    return s


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def cache_path(path):
    return os.path.join(CACHE_DIR, hashlib.sha1(path.encode("utf-8")).hexdigest() + ".html")


def fetch(path, delay, refresh=False):
    """Seite laden (mit Cache + per-Worker Delay). Thread-safe."""
    cp = cache_path(path)
    if not refresh and os.path.exists(cp):
        with _stats_lock:
            _stats["cache"] += 1
        with open(cp, "r", encoding="utf-8") as f:
            return f.read()

    sess = get_session()
    for attempt in range(4):
        last_req = getattr(_tls, "last_request", 0.0)
        wait = delay - (time.time() - last_req)
        if wait > 0:
            time.sleep(wait)
        _tls.last_request = time.time()
        try:
            r = sess.get(BASE + path, timeout=45)
            with _stats_lock:
                _stats["net"] += 1
            if r.status_code == 404:
                log(f"  404: {path}")
                return None
            r.raise_for_status()
            r.encoding = "utf-8"
            text = r.text
            os.makedirs(CACHE_DIR, exist_ok=True)
            tmp = f"{cp}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, cp)
            return text
        except requests.RequestException as e:
            backoff = max(delay, 1.0) * (attempt + 2)
            log(f"  Fehler bei {path}: {e} -> neuer Versuch in {backoff:.0f}s")
            time.sleep(backoff)
    log(f"  Aufgegeben: {path}")
    return None


# ---------------------------------------------------------------- Parsing

def clean(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def norm_href(href):
    href = html.unescape(href).split("#")[0].strip()
    return href


def section(page, div_id):
    """Inhalt eines <div id="..."> Blocks bis zum naechsten Auswahl-Block."""
    m = re.search(r'<div id="%s"' % re.escape(div_id), page)
    if not m:
        return ""
    rest = page[m.end():]
    end = re.search(r'<div id="(modell-liste|baujahr-liste|fahrzeug-liste)"|</article>', rest)
    return rest[: end.start()] if end else rest


def parse_models(page):
    sec = section(page, "modell-liste")
    out = []
    for m in re.finditer(r'<a href="([^"]+)" title="([^"]*)"', sec):
        href = norm_href(m.group(1))
        if href in ("#", ""):
            continue
        out.append({"name": clean(m.group(2)), "path": href})
    return out


def fmt_years(s):
    s = clean(s).replace("->", ">")
    s = re.sub(r"\s*>\s*", " – ", s).strip(" –")
    m = re.match(r"^(.*?)\s*–\s*\.\.\.$", s)
    if m:
        s = "ab " + m.group(1)
    return re.sub(r"\s+", " ", s).strip()


def parse_generations(page):
    sec = section(page, "baujahr-liste")
    out = []
    for m in re.finditer(
        r'<a href="([^"]+)"[^>]*>\s*<span class="left">(.*?)</span>\s*<span class="right">(.*?)</span>',
        sec, re.S,
    ):
        name, years = clean(m.group(2)), clean(m.group(3))
        if not years:  # ohne Generationsname steht das Baujahr links
            name, years = "", name
        out.append({"name": name, "years": fmt_years(years), "path": norm_href(m.group(1))})
    return out


def parse_engines(page):
    sec = section(page, "fahrzeug-liste")
    out = []
    # Gruppen nach Kraftstoff (<h5>Benzin</h5> ...)
    groups = re.split(r'<div class="group">', sec)
    for g in groups[1:]:
        fm = re.search(r"<h5>(.*?)</h5>", g, re.S)
        fuel = clean(fm.group(1)) if fm else ""
        for li in re.findall(r'<li class="views-row">(.*?)</li>', g, re.S):
            am = re.search(
                r'<a href="([^"]+)"[^>]*>\s*<span class="left">(.*?)</span>\s*<span class="right">(.*?)</span>',
                li, re.S,
            )
            if not am:
                continue
            right = clean(am.group(3))
            kw = re.search(r"(\d+)\s*kW", right, re.I)
            ps = re.search(r"(\d+)\s*Ps", right, re.I)
            tip = re.search(r'<div class="tooltip info"><span>(.*?)</span>', li, re.S)
            in_dev = bool(re.search(r'in-development|tooltip show development|In Entwicklung', li, re.I))
            out.append({
                "name": clean(am.group(2)),
                "fuel": fuel,
                "kw": int(kw.group(1)) if kw else None,
                "ps": int(ps.group(1)) if ps else None,
                "info": clean(tip.group(1)) if tip else "",
                "dev": in_dev,
                "path": norm_href(am.group(1)),
            })
    return out


def _num(s):
    m = re.search(r"(\d+)", (s or "").replace(".", ""))
    return int(m.group(1)) if m else None


def parse_stages(page):
    """Stufe 1/2/... Werte: [{stage, ps:[orig, tuned], nm:[orig, tuned]}]."""
    stages = []
    starts = [(m.start(), int(m.group(1))) for m in
              re.finditer(r'<div class="[^"]*\bstufe(\d)\s+content\s+stufe\b', page)]
    for i, (pos, nr) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else len(page)
        block = page[pos:end]
        st = {"stage": nr}
        for key, cls in (("ps", "leistung"), ("nm", "drehmoment")):
            rm = re.search(
                r'<div class="row %s clearfix">.*?<div class="original">(.*?)</div>\s*<div class="danach">(.*?)</div>' % cls,
                block, re.S,
            )
            if rm:
                st[key] = [_num(clean(rm.group(1))), _num(clean(rm.group(2)))]
        if "ps" in st or "nm" in st:
            stages.append(st)
    return stages


# ---------------------------------------------------------------- Crawl

def get_brands(delay, refresh):
    csv_text = fetch("/sites/default/files/search-autocomplete/search-marken.csv", delay, refresh)
    brands = []
    for line in (csv_text or "").splitlines():
        m = re.match(r'"([^"]+)";"/pkw/([^"]+)"', line.strip())
        if m:
            brands.append({"name": m.group(1).strip(), "slug": m.group(2).strip()})
    if not brands:  # Fallback: Uebersichtsseite
        page = fetch("/pkw", delay, refresh) or ""
        seen = set()
        for m in re.finditer(r'href="/pkw/([a-z0-9\-]+)"[^>]*>(.*?)</a>', page, re.S):
            if m.group(1) not in seen:
                seen.add(m.group(1))
                brands.append({"slug": m.group(1), "name": clean(m.group(2)) or m.group(1).title()})

    def order(b):
        return (PRIORITY.index(b["slug"]) if b["slug"] in PRIORITY else len(PRIORITY), b["name"].lower())

    return sorted(brands, key=order)


def crawl_model(brand_name, model, get, build_only, workers=1):
    mpage = get(model["path"])
    if not mpage:
        return None, 1
    gens = parse_generations(mpage)
    if workers > 1 and not build_only and len(gens) > 1:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            gpages = list(ex.map(lambda g: get(g["path"]), gens))
    else:
        gpages = [get(g["path"]) for g in gens]

    m_out = {"name": model["name"], "generations": []}
    missing = 0
    gen_entries = []
    engine_paths = []
    for gen, gpage in zip(gens, gpages):
        if not gpage:
            missing += 1
            continue
        engines = parse_engines(gpage)
        gen_entries.append((gen, engines))
        for eng in engines:
            if not (eng.get("dev") or not eng["path"] or eng["path"] == "#"):
                engine_paths.append(eng["path"])

    if workers > 1 and not build_only and len(engine_paths) > 1:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            epage_map = dict(zip(engine_paths, ex.map(get, engine_paths)))
    else:
        epage_map = {p: get(p) for p in engine_paths}

    for gen, engines in gen_entries:
        g_out = {"name": gen["name"], "years": gen["years"], "engines": []}
        for eng in engines:
            skip = eng.get("dev") or not eng["path"] or eng["path"] == "#"
            epage = None if skip else epage_map.get(eng["path"])
            stages = parse_stages(epage) if epage else []
            if not epage and not skip:
                missing += 1
            e_out = {k: v for k, v in eng.items() if k != "path" and v not in (None, "", False)}
            if stages:
                e_out["stages"] = stages
            g_out["engines"].append(e_out)
        if g_out["engines"]:
            m_out["generations"].append(g_out)
    if not build_only:
        log(f"  {brand_name} {model['name']}: fertig "
            f"(Netz: {_stats['net']}, Cache: {_stats['cache']})")
    return (m_out if m_out["generations"] else None), missing


def crawl_brand(brand, delay, refresh, build_only, workers=1):
    """Komplette Marke einlesen. build_only=True -> nur aus Cache (keine Requests)."""
    def get(path):
        if build_only:
            cp = cache_path(path)
            if not os.path.exists(cp):
                return None
            with open(cp, "r", encoding="utf-8") as f:
                return f.read()
        return fetch(path, delay, refresh)

    page = get(f"/pkw/{brand['slug']}")
    if not page:
        return None
    result = {"name": brand["name"], "slug": brand["slug"], "models": []}
    missing = 0
    for model in parse_models(page):
        m_out, m_missing = crawl_model(brand["name"], model, get, build_only, workers=workers)
        missing += m_missing
        if m_out:
            result["models"].append(m_out)
    result["complete"] = missing == 0
    return result


def load_existing_brands():
    """Bereits exportierte Marken aus data/chiptuning/brands/*.js einlesen."""
    existing = {}
    if not os.path.isdir(OUT_BRANDS_DIR):
        return existing
    for fn in sorted(os.listdir(OUT_BRANDS_DIR)):
        if not fn.endswith(".js"):
            continue
        with open(os.path.join(OUT_BRANDS_DIR, fn), "r", encoding="utf-8") as f:
            txt = f.read()
        m = re.search(r"window\.CT_BRAND_LOADED&&window\.CT_BRAND_LOADED\((\{.*\})\);", txt, re.S)
        if m:
            data = json.loads(m.group(1))
            existing[data["slug"]] = data
    return existing


def run_incremental(brands, delay, refresh, max_minutes, workers=1):
    """Prueft alle Marken auf neue Modelle und ergaenzt nur fehlende Modelle."""
    existing = load_existing_brands()
    results = dict(existing)
    changed = False
    deadline = time.time() + max_minutes * 60 if max_minutes else None

    for i, b in enumerate(brands, 1):
        if deadline and time.time() >= deadline:
            log(f"Zeitlimit ({max_minutes} min) erreicht – speichere Zwischenstand.")
            break
        log(f"[{i}/{len(brands)}] Pruefe {b['name']} ...")
        page = fetch(f"/pkw/{b['slug']}", delay, refresh)
        if not page:
            continue
        cur_brand = results.get(b["slug"]) or {"name": b["name"], "slug": b["slug"], "models": []}
        known = {m["name"].lower() for m in cur_brand.get("models", [])}
        new_models = [m for m in parse_models(page) if m["name"].lower() not in known]
        if not new_models:
            continue
        log(f"  {len(new_models)} neue(s) Modell(e) fuer {b['name']}: {', '.join(m['name'] for m in new_models)}")
        for model in new_models:
            if deadline and time.time() >= deadline:
                log(f"Zeitlimit ({max_minutes} min) erreicht – speichere Zwischenstand.")
                break
            m_out, _ = crawl_model(b["name"], model, lambda p: fetch(p, delay, refresh), False, workers=workers)
            if m_out:
                cur_brand["models"].append(m_out)
                changed = True
        if cur_brand["models"]:
            cur_brand["models"].sort(key=lambda m: m["name"].lower())
            results[b["slug"]] = cur_brand
            if changed:
                export(list(results.values()))

    if changed:
        export(list(results.values()))
    else:
        log("Keine neuen Modelle gefunden – Datenbank ist aktuell.")


# ---------------------------------------------------------------- Export

def write_js(path, var_expr, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"/* Automatisch erzeugt von scripts/scrape_chiptuning.py - nicht manuell bearbeiten */\n{var_expr}({payload});\n")


def export(brand_results):
    index = []
    for b in brand_results:
        engines = sum(len(g["engines"]) for m in b["models"] for g in m["generations"])
        if engines == 0:
            continue
        write_js(os.path.join(OUT_BRANDS_DIR, f"{b['slug']}.js"),
                 f"window.CT_BRAND_LOADED&&window.CT_BRAND_LOADED", b)
        index.append({"slug": b["slug"], "name": b["name"], "models": len(b["models"]), "engines": engines})
    index.sort(key=lambda x: x["name"].lower())
    write_js(os.path.join(OUT_DIR, "brands.js"), "window.CT_SET_BRANDS&&window.CT_SET_BRANDS", {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "source": "GP-Tuning (Partnerdaten)",
        "brands": index,
    })
    log(f"Export: {len(index)} Marken, {sum(i['engines'] for i in index)} Motoren -> {OUT_DIR}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--brands", nargs="*", help="Nur diese Marken-Slugs (z. B. audi bmw)")
    ap.add_argument("--delay", type=float, default=10.0, help="Sekunden zwischen Requests (robots.txt: 10)")
    ap.add_argument("--refresh", action="store_true", help="Cache ignorieren und alles neu laden")
    ap.add_argument("--build-only", action="store_true", help="Keine Requests, nur Export aus Cache")
    ap.add_argument("--incremental", action="store_true", help="Nur neue Marken/Modelle gegen data/chiptuning/ pruefen und ergaenzen")
    ap.add_argument("--max-minutes", type=float, default=None, help="Maximale Laufzeit in Minuten (fuer CI/CD)")
    ap.add_argument("--workers", type=int, default=1, help="Parallele Worker-Threads (z. B. 5)")
    args = ap.parse_args()

    brands = get_brands(args.delay, args.refresh) if not args.build_only else None
    if args.build_only:
        cp = cache_path("/sites/default/files/search-autocomplete/search-marken.csv")
        if not os.path.exists(cp):
            sys.exit("Kein Cache vorhanden - zuerst ohne --build-only ausfuehren.")
        brands = get_brands(args.delay, False)

    if args.brands:
        wanted = set(args.brands)
        brands = [b for b in brands if b["slug"] in wanted]
    log(f"{len(brands)} Marken: {', '.join(b['slug'] for b in brands)}")

    if args.incremental:
        run_incremental(brands, args.delay, args.refresh, args.max_minutes, workers=max(1, args.workers))
        log(f"Fertig. Requests: {_stats['net']}, aus Cache: {_stats['cache']}")
        return

    results = {}
    # bereits vorhandene (gecachte) Marken sofort exportieren, damit die Seite
    # auch waehrend eines laufenden Crawls alle fertigen Marken anzeigt
    for b in get_brands(args.delay, False):
        r = crawl_brand(b, args.delay, False, build_only=True)
        if r and r["models"]:
            results[b["slug"]] = r

    if not args.build_only:
        for i, b in enumerate(brands, 1):
            log(f"[{i}/{len(brands)}] {b['name']} ...")
            r = crawl_brand(b, args.delay, args.refresh, build_only=False, workers=max(1, args.workers))
            if r:
                results[b["slug"]] = r
                export(list(results.values()))

    export(list(results.values()))
    log(f"Fertig. Requests: {_stats['net']}, aus Cache: {_stats['cache']}")


if __name__ == "__main__":
    main()

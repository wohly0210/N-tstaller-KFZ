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
CATEGORIES = {
    "pkw": {
        "label": "PKW",
        "prefix": "/pkw",
        "out_dir": OUT_DIR,
        "priority": [
            "volkswagen", "audi", "bmw", "mercedes", "skoda", "seat", "cupra", "opel",
            "ford", "renault", "peugeot", "toyota", "hyundai", "kia", "fiat", "citroen",
            "dacia", "mazda", "volvo", "nissan", "porsche", "mini", "land-rover",
            "suzuki", "mitsubishi", "jeep", "alfa-romeo", "honda", "subaru", "ds",
            "jaguar", "lexus", "iveco", "ssangyong", "mg",
        ],
    },
    "traktor": {
        "label": "Traktor",
        "prefix": "/traktor",
        "out_dir": os.path.join(OUT_DIR, "traktor"),
        "priority": [
            "fendt", "john-deere", "steyr", "case", "new-holland", "claas",
            "deutz", "massey-ferguson", "valtra", "lindner", "same", "lamborghini",
            "landini", "kubota", "jcb", "caterpillar", "manitou",
        ],
    },
}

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
    # Manche Modelle (z. B. Wiesmann, Rolls-Royce, BMW Z3) haben keine Baujahr-Ebene:
    # dann steht view-fahrzeuge direkt in #baujahr-liste statt view-baujahre.
    if "view-fahrzeuge" in sec and "view-baujahre" not in sec:
        return []
    out = []
    for m in re.finditer(
        r'<a href="([^"]+)"[^>]*>\s*<span class="left">(.*?)</span>\s*<span class="right">(.*?)</span>',
        sec, re.S,
    ):
        href = norm_href(m.group(1))
        if href in ("#", ""):
            continue
        name, years = clean(m.group(2)), clean(m.group(3))
        if not years:  # ohne Generationsname steht das Baujahr links
            name, years = "", name
        out.append({"name": name, "years": fmt_years(years), "path": href})
    return out


def parse_engines(page):
    sec = section(page, "fahrzeug-liste")
    if not sec:
        b_sec = section(page, "baujahr-liste")
        if "view-fahrzeuge" in b_sec and "view-baujahre" not in b_sec:
            sec = b_sec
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

def get_brands(delay, refresh, category="pkw"):
    cfg = CATEGORIES[category]
    prefix = cfg["prefix"]
    prio = cfg["priority"]
    csv_text = fetch("/sites/default/files/search-autocomplete/search-marken.csv", delay, refresh)
    brands = []
    pat = re.compile(r'"([^"]+)";"' + re.escape(prefix) + r'/([^"]+)"')
    for line in (csv_text or "").splitlines():
        m = pat.match(line.strip())
        if m:
            brands.append({"name": m.group(1).strip(), "slug": m.group(2).strip()})
    if not brands:  # Fallback: Uebersichtsseite
        page = fetch(prefix, delay, refresh) or ""
        seen = set()
        for m in re.finditer(r'href="' + re.escape(prefix) + r'/([a-z0-9\-]+)"[^>]*>(.*?)</a>', page, re.S):
            if m.group(1) not in seen:
                seen.add(m.group(1))
                brands.append({"slug": m.group(1), "name": clean(m.group(2)) or m.group(1).title()})

    def order(b):
        return (prio.index(b["slug"]) if b["slug"] in prio else len(prio), b["name"].lower())

    return sorted(brands, key=order)


def _engine_key(eng):
    return (
        eng.get("name", ""),
        eng.get("fuel", ""),
        eng.get("ps"),
        eng.get("kw"),
        eng.get("info", ""),
    )


def _gen_key(gen):
    return (gen.get("name", ""), gen.get("years", ""))


def _map_get(get, paths, workers, executor=None):
    if not paths:
        return {}
    unique = list(dict.fromkeys(paths))
    if executor is not None and len(unique) > 1:
        return dict(zip(unique, executor.map(get, unique)))
    if workers > 1 and len(unique) > 1:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            return dict(zip(unique, ex.map(get, unique)))
    return {p: get(p) for p in unique}


def crawl_model(brand_name, model, get, build_only, workers=1, existing_model=None, executor=None):
    mpage = get(model["path"])
    if not mpage:
        return existing_model, 1

    gens = parse_generations(mpage)
    direct_engines = None
    if not gens:
        direct_engines = parse_engines(mpage)
        if direct_engines:
            gens = [{"name": "", "years": "Alle Baujahre", "path": None}]

    if direct_engines is not None:
        gpages = [None]
    elif build_only:
        gpages = [get(g["path"]) for g in gens]
    else:
        gpage_map = _map_get(get, [g["path"] for g in gens if g.get("path")], workers, executor)
        gpages = [gpage_map.get(g["path"]) for g in gens]

    existing_gens = {}
    if existing_model:
        for eg in existing_model.get("generations", []):
            existing_gens[_gen_key(eg)] = eg

    m_out = {"name": model["name"], "generations": []}
    missing = 0
    gen_entries = []
    engine_paths = []
    fetched_new_engines = 0

    for gen, gpage in zip(gens, gpages):
        ex_gen = existing_gens.get(_gen_key(gen))
        if direct_engines is not None:
            engines = direct_engines
        elif not gpage:
            missing += 1
            if ex_gen:
                gen_entries.append((gen, None, ex_gen))
            continue
        else:
            engines = parse_engines(gpage)

        ex_engs = {_engine_key(ee): ee for ee in (ex_gen.get("engines", []) if ex_gen else [])}
        gen_entries.append((gen, engines, ex_gen))
        for eng in engines:
            skip = eng.get("dev") or not eng["path"] or eng["path"] == "#"
            if skip:
                continue
            prev_e = ex_engs.get(_engine_key(eng))
            if prev_e and not prev_e.get("dev") and prev_e.get("stages"):
                continue
            engine_paths.append(eng["path"])

    if build_only:
        epage_map = {p: get(p) for p in engine_paths}
    else:
        epage_map = _map_get(get, engine_paths, workers, executor)

    for gen, engines, ex_gen in gen_entries:
        if engines is None:
            if ex_gen and ex_gen.get("engines"):
                m_out["generations"].append(ex_gen)
            continue
        ex_engs = {_engine_key(ee): ee for ee in (ex_gen.get("engines", []) if ex_gen else [])}
        g_out = {"name": gen["name"], "years": gen["years"], "engines": []}
        for eng in engines:
            skip = eng.get("dev") or not eng["path"] or eng["path"] == "#"
            prev_e = ex_engs.get(_engine_key(eng))
            reused_stages = None
            epage = None
            if not skip:
                if prev_e and not prev_e.get("dev") and prev_e.get("stages"):
                    reused_stages = prev_e["stages"]
                else:
                    epage = epage_map.get(eng["path"])
                    if epage:
                        fetched_new_engines += 1
                    else:
                        missing += 1
            stages = reused_stages if reused_stages is not None else (parse_stages(epage) if epage else [])
            if not stages and not skip and prev_e and prev_e.get("stages"):
                stages = prev_e["stages"]
            e_out = {k: v for k, v in eng.items() if k != "path" and v not in (None, "", False)}
            if stages:
                e_out["stages"] = stages
            g_out["engines"].append(e_out)
        if g_out["engines"]:
            m_out["generations"].append(g_out)

    if not build_only and (existing_model is None or fetched_new_engines > 0 or m_out != existing_model):
        log(f"  {brand_name} {model['name']}: fertig "
            f"(Netz: {_stats['net']}, Cache: {_stats['cache']})")
    return (m_out if m_out["generations"] else None), missing


def crawl_brand(brand, delay, refresh, build_only, workers=1, category="pkw"):
    """Komplette Marke einlesen. build_only=True -> nur aus Cache (keine Requests)."""
    prefix = CATEGORIES[category]["prefix"]

    def get(path):
        if build_only:
            cp = cache_path(path)
            if not os.path.exists(cp):
                return None
            with open(cp, "r", encoding="utf-8") as f:
                return f.read()
        return fetch(path, delay, refresh)

    page = get(f"{prefix}/{brand['slug']}")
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


def load_existing_brands(category="pkw"):
    """Bereits exportierte Marken aus data/chiptuning/[traktor/]brands/*.js einlesen."""
    brands_dir = os.path.join(CATEGORIES[category]["out_dir"], "brands")
    existing = {}
    if not os.path.isdir(brands_dir):
        return existing
    for fn in sorted(os.listdir(brands_dir)):
        if not fn.endswith(".js"):
            continue
        with open(os.path.join(brands_dir, fn), "r", encoding="utf-8") as f:
            txt = f.read()
        m = re.search(r"window\.CT_BRAND_LOADED&&window\.CT_BRAND_LOADED\((\{.*\})\);", txt, re.S)
        if m:
            data = json.loads(m.group(1))
            existing[data["slug"]] = data
    return existing


def run_incremental(brands, delay, refresh, max_minutes, workers=1, category="pkw", deadline=None):
    """Synchronisiert alle Marken, Modelle, Generationen und Motoren mit gp-tuning.at."""
    cfg = CATEGORIES[category]
    prefix = cfg["prefix"]
    existing = load_existing_brands(category)
    results = dict(existing)
    changed = False
    if deadline is None and max_minutes:
        deadline = time.time() + max_minutes * 60
    mem_cache = {}
    mem_lock = threading.Lock()

    def get(p):
        with mem_lock:
            if p in mem_cache:
                return mem_cache[p]
        val = fetch(p, delay, refresh=True)
        with mem_lock:
            mem_cache[p] = val
        return val

    executor = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
    try:
        for i, b in enumerate(brands, 1):
            if deadline and time.time() >= deadline:
                log(f"Zeitlimit ({max_minutes} min) erreicht – speichere Zwischenstand.")
                break
            log(f"[{cfg['label']} {i}/{len(brands)}] Pruefe {b['name']} ...")
            page = get(f"{prefix}/{b['slug']}")
            if not page:
                continue
            site_models = parse_models(page)
            if not site_models:
                continue

            prev_brand = existing.get(b["slug"])
            prev_models = {m["name"].lower(): m for m in (prev_brand.get("models", []) if prev_brand else [])}
            new_names = [m["name"] for m in site_models if m["name"].lower() not in prev_models]
            if new_names:
                log(f"  {len(new_names)} neue(s) Modell(e) fuer {b['name']}: {', '.join(new_names)}")

            # Modell- und Generationenseiten je Marke gebuendelt laden (persistente Worker + Keep-Alive)
            mpages = _map_get(get, [m["path"] for m in site_models], workers, executor)
            gen_paths = [
                g["path"]
                for m in site_models
                for g in parse_generations(mpages.get(m["path"]) or "")
                if g.get("path")
            ]
            _map_get(get, gen_paths, workers, executor)

            merged_models = dict(prev_models)
            site_keys = {m["name"].lower() for m in site_models}
            timed_out = False
            for model in site_models:
                if deadline and time.time() >= deadline:
                    log(f"Zeitlimit ({max_minutes} min) erreicht – speichere Zwischenstand.")
                    timed_out = True
                    break
                key = model["name"].lower()
                ex_m = prev_models.get(key)
                m_out, _ = crawl_model(
                    b["name"], model, get, False, workers=workers, existing_model=ex_m, executor=executor
                )
                if m_out:
                    merged_models[key] = m_out
                elif key in merged_models and ex_m is None:
                    merged_models.pop(key, None)

            if not timed_out:
                merged_models = {k: v for k, v in merged_models.items() if k in site_keys}

            updated_models = sorted(merged_models.values(), key=lambda m: m["name"].lower())
            if not updated_models:
                continue

            cur_brand = {"name": b["name"], "slug": b["slug"], "models": updated_models}
            if prev_brand is None or cur_brand != {"name": prev_brand["name"], "slug": prev_brand["slug"], "models": prev_brand.get("models", [])}:
                results[b["slug"]] = cur_brand
                changed = True
                export(list(results.values()), category=category)
    finally:
        if executor is not None:
            executor.shutdown(wait=True)

    if changed:
        export(list(results.values()), category=category)
    else:
        log(f"[{cfg['label']}] Keine Aenderungen gefunden – Datenbank ist aktuell.")


# ---------------------------------------------------------------- Export

def write_js(path, var_expr, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"/* Automatisch erzeugt von scripts/scrape_chiptuning.py - nicht manuell bearbeiten */\n{var_expr}({payload});\n")


def export(brand_results, category="pkw"):
    out_dir = CATEGORIES[category]["out_dir"]
    brands_dir = os.path.join(out_dir, "brands")
    index = []
    for b in brand_results:
        engines = sum(len(g["engines"]) for m in b["models"] for g in m["generations"])
        if engines == 0:
            continue
        write_js(os.path.join(brands_dir, f"{b['slug']}.js"),
                 "window.CT_BRAND_LOADED&&window.CT_BRAND_LOADED", b)
        index.append({"slug": b["slug"], "name": b["name"], "models": len(b["models"]), "engines": engines})
    index.sort(key=lambda x: x["name"].lower())
    write_js(os.path.join(out_dir, "brands.js"), "window.CT_SET_BRANDS&&window.CT_SET_BRANDS", {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "source": "GP-Tuning (Partnerdaten)",
        "brands": index,
    })
    log(f"Export [{CATEGORIES[category]['label']}]: {len(index)} Marken, {sum(i['engines'] for i in index)} Motoren -> {out_dir}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--category", nargs="+", choices=["pkw", "traktor", "all"], default=["all"],
                    help="Kategorie(n): pkw, traktor oder all (Standard: all)")
    ap.add_argument("--brands", nargs="*", help="Nur diese Marken-Slugs (z. B. audi bmw)")
    ap.add_argument("--delay", type=float, default=10.0, help="Sekunden zwischen Requests (robots.txt: 10)")
    ap.add_argument("--refresh", action="store_true", help="Cache ignorieren und alles neu laden")
    ap.add_argument("--build-only", action="store_true", help="Keine Requests, nur Export aus Cache")
    ap.add_argument("--incremental", action="store_true", help="Nur neue/geaenderte Daten gegen data/chiptuning/ pruefen und ergaenzen")
    ap.add_argument("--max-minutes", type=float, default=None, help="Maximale Laufzeit in Minuten (fuer CI/CD)")
    ap.add_argument("--workers", type=int, default=1, help="Parallele Worker-Threads (z. B. 5)")
    args = ap.parse_args()

    cats = ["pkw", "traktor"] if "all" in args.category else list(dict.fromkeys(args.category))
    if args.build_only:
        cp = cache_path("/sites/default/files/search-autocomplete/search-marken.csv")
        if not os.path.exists(cp):
            sys.exit("Kein Cache vorhanden - zuerst ohne --build-only ausfuehren.")

    deadline = time.time() + args.max_minutes * 60 if args.max_minutes else None
    for cat in cats:
        brands = get_brands(args.delay, (args.refresh or args.incremental) and not args.build_only, category=cat)
        if args.brands:
            wanted = set(args.brands)
            brands = [b for b in brands if b["slug"] in wanted]
        log(f"[{CATEGORIES[cat]['label']}] {len(brands)} Marken: {', '.join(b['slug'] for b in brands)}")
        if not brands:
            continue

        if args.incremental:
            run_incremental(brands, args.delay, args.refresh, args.max_minutes,
                            workers=max(1, args.workers), category=cat, deadline=deadline)
            continue

        results = {}
        for b in get_brands(args.delay, False, category=cat):
            r = crawl_brand(b, args.delay, False, build_only=True, category=cat)
            if r and r["models"]:
                results[b["slug"]] = r

        if not args.build_only:
            for i, b in enumerate(brands, 1):
                log(f"[{CATEGORIES[cat]['label']} {i}/{len(brands)}] {b['name']} ...")
                r = crawl_brand(b, args.delay, args.refresh, build_only=False, workers=max(1, args.workers), category=cat)
                if r:
                    results[b["slug"]] = r
                    export(list(results.values()), category=cat)

        export(list(results.values()), category=cat)

    log(f"Fertig. Requests: {_stats['net']}, aus Cache: {_stats['cache']}")


if __name__ == "__main__":
    main()

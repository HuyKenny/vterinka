#!/usr/bin/env python3
"""Build the static vterinka.cz site into dist/ from data/raw/*.jsonl.gz.

    VT_ENV=production python3 scripts/build.py      # indexable build (default: staging = noindex everywhere)
    VT_MAX_PRODUCTS=20000 python3 scripts/build.py  # cap product pages (staging on workers.dev has no shards)

Output is plain files: Workers static assets serve them for free. When the site has more files than one Worker version
may hold (20 000 on Workers Free), scripts/deploy.py moves /produkt/<prefix>… (and /data/) into the existing shard Workers.
State (stable slugs, price history, gone products, content hashes) lives in data/state/state.json.gz.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import statistics
import sys
import time
from collections import Counter, defaultdict
from urllib.parse import quote
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import catalog as C
import golinks as GL  # noqa: E402
import render as R  # noqa: E402
import taxonomy as X  # noqa: E402
import landings as LD  # noqa: E402
import texts as TX  # noqa: E402
import subcats as SC  # noqa: E402  (registers the subcategories in X.TREE / X.ICON)

APP = Path(__file__).resolve().parent.parent
DIST = APP / "dist"
BASE = os.environ.get("VT_BASE", "https://vterinka.cz")
ENV = os.environ.get("VT_ENV", "staging")
GA4 = os.environ.get("GA4_ID", "")
INDEXNOW_KEY = os.environ.get("INDEXNOW_KEY", "")
MAX_PRODUCTS = int(os.environ.get("VT_MAX_PRODUCTS", "0"))
MAX_PAGES = 30
JSON_ITEMS = 3000
E = R.E
TODAY = date.today()
TODAY_CZ = f"{TODAY.day}. {TODAY.month}. {TODAY.year}"
DAY = TODAY.toordinal()
SUFFIX = R.SUFFIX
HOME = ("Vteřinka", "/")


def ld_text(t):
    """Shop description for structured data: feed separators (" - - ", "--", runs of dashes/spaces) collapsed into one dash."""
    t = re.sub(r"(?:\s*[-–—]\s*){2,}", " – ", t or "")
    return re.sub(r"\s{2,}", " ", t).strip(" –-")


def log(m):
    print(m, file=sys.stderr, flush=True)


INLINE_SCRIPT = re.compile(rb'<script(?: type="speculationrules")?>(.*?)</script>', re.S)


class Out:
    def __init__(self, state):
        self.hashes = state.setdefault("hash", {})
        self.lastmod = state.setdefault("lastmod", {})
        self.changed, self.files, self.sitemap = [], 0, defaultdict(list)
        self.seen = set()
        self.script_hashes = set()      # CSP: inline scripts are allowed by hash, never 'unsafe-inline'

    def write(self, rel, content):
        p = DIST / rel.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode() if isinstance(content, str) else content
        p.write_bytes(data)
        self.files += 1
        if rel.endswith(".html") and b"<script" in data:
            for m in INLINE_SCRIPT.finditer(data):
                self.script_hashes.add(base64.b64encode(hashlib.sha256(m.group(1)).digest()).decode())
        return data

    def page(self, path, html, group=None, index=True):
        if path in self.seen:
            raise SystemExit(f"duplicate page {path}")
        self.seen.add(path)
        data = self.write(path + "index.html", html)
        h = hashlib.md5(re.sub("Poslední aktualizace [^<]+".encode(), b"", data)).hexdigest()[:12]
        if self.hashes.get(path) != h:
            self.hashes[path] = h
            self.lastmod[path] = TODAY.isoformat()
            if index:
                self.changed.append(path)
        if group and index:
            self.sitemap[group].append(path)


CAT_CAP = int(os.environ.get("VT_CAT_CAP", "4000"))   # jewellery: enough to choose from; watches (the core of the site) are not capped (WATCH_CAP)
WATCH_CAP = int(os.environ.get("VT_WATCH_CAP", "0"))
MIN_CAT = 5                                              # a category is public (nav, tiles, sitemap) from this many products (Kenny 16. 11.: 5 is enough, feeds fill it later)
# Workers Free (22. 12. 2026, Kenny: stay free, fewer products and categories are fine): 20 000 files per Worker version and
# no new Workers, so the whole site must fit the 2 Workers that exist (deploy.py: main + 1 shard). Budgets in files:
FILE_LIMIT = int(os.environ.get("VT_FILE_LIMIT", "18500"))          # per Worker (deploy.py uses the same number)
MAIN_BUDGET = int(os.environ.get("VT_MAIN_BUDGET", "13500"))        # main Worker pages except /produkt/ and /data/ (/data/, ~3 000 files, stays in main)
PRODUCT_BUDGET = int(os.environ.get("VT_PRODUCT_BUDGET", "16000"))  # product pages: the shard holds them and the stubs
STUB_CAP = int(os.environ.get("VT_STUB_CAP", "1500"))               # dead product URLs that still get a file (GSC / 404 hits)
WATCH_WEIGHT = 2                                                     # watches are the core of the site: twice the jewellery cap
KEEP_FILE = APP / "data/keep-urls.txt"   # product slugs with Google impressions or 404 hits, most valuable first (scripts/keep_urls.py)


def quality(p):
    """How useful a product is to a shopper comparing prices: more shops first, then a photo, a brand, a known width,
    a real discount, variants and a description."""
    return (100 * (len(p["offers"]) - 1) + (20 if p["img"] else 0) + (10 if p["brand"] else 0) + (10 if p.get("wmin") else 0)
            + (5 if R.Site.discount(p) >= 10 else 0) + 2 * min(len(p.get("variants") or []), 5) + (5 if len(p.get("desc") or "") >= 120 else 0))


def cat_order(ps, keep_ids):
    """One category's products, most worth a page first: products with Google impressions / 404 hits (keep_ids), then
    products in 2+ shops, then the rest round-robin over the shops (each shop's best first), so one big shop cannot fill
    a category on its own. Deterministic (ties by id), so the same feed gives the same selection every night."""
    ps = sorted(ps, key=lambda p: (-quality(p), p["id"]))
    first = [p for p in ps if p["id"] in keep_ids]
    multi = [p for p in ps if len(p["offers"]) > 1 and p["id"] not in keep_ids]
    queues = defaultdict(list)
    for p in ps:
        if len(p["offers"]) == 1 and p["id"] not in keep_ids:
            queues[p["offers"][0]["shop"]].append(p)
    order = sorted(queues, key=lambda sid: (-quality(queues[sid][0]), sid))
    picked = first + multi
    while any(queues.values()):
        for sid in order:
            if queues[sid]:
                picked.append(queues[sid].pop(0))
    return picked


def cap_categories(products, cap, budget=0, keep_ids=frozenset()):
    """At most `cap` products per jewellery (sub)category (watches: WATCH_CAP, 0 = none), and at most `budget` products
    in all (Workers Free file limit): the caps are lowered evenly ("water filling", watches keep WATCH_WEIGHT times the
    jewellery cap) until the total fits, so small categories stay whole and every category keeps its best products.
    Products with Google impressions are never capped out unless they alone exceed the budget."""
    by_cat = defaultdict(list)
    for p in products:
        by_cat[p.get("sub") or p["cat"]].append(p)     # a subcategory has its own cap: big categories show more of the feed
    ordered = {k: cat_order(ps, keep_ids) for k, ps in by_cat.items()}
    forced = {k: sum(1 for p in ps if p["id"] in keep_ids) for k, ps in ordered.items()}
    base = lambda k: (WATCH_CAP or 10 ** 9) if k in X.WATCH_CATS else (cap or 10 ** 9)
    lim = lambda k, c: min(base(k), c * (WATCH_WEIGHT if k in X.WATCH_CATS else 1))
    total = lambda c: sum(max(min(len(ps), lim(k, c)), forced[k]) for k, ps in ordered.items())
    c = 10 ** 9
    if budget and total(c) > budget:
        lo, hi = 1, max(len(ps) for ps in ordered.values())
        while lo < hi:                                 # the largest cap whose total fits the budget
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if total(mid) <= budget else (lo, mid - 1)
        log(f"product budget {budget}: jewellery cap {lo}, watches {lo * WATCH_WEIGHT}")
        c = lo
    keep, capped = [], {}
    for k, ps in ordered.items():
        n = max(min(len(ps), lim(k, c)), forced[k])
        keep += ps[:n]
        if len(ps) > n:
            capped[k] = len(ps) - n
    return keep, capped


def load_keep():
    """Product slugs worth keeping (Google impressions, 404 hits), most valuable first."""
    if not KEEP_FILE.exists():
        return []
    return [l.split("\t")[0].strip() for l in KEEP_FILE.read_text().splitlines() if l.strip() and not l.startswith("#")]


def plan_listings(fixed, cats, others, budget):
    """Pagination that fits the main Worker. cats / others: item counts of category-like listings (rooms, categories,
    subcategories) and of the rest (landings, brands, shops, sale). Categories get the deeper pagination, the others a
    third of it; page 2+ are noindex anyway and every listing loads all its products (up to JSON_ITEMS) for filters and
    "Načíst další". Returns (pages for categories, pages for others) or None when even one page each does not fit."""
    pages = lambda n, m: max(1, min(-(-n // R.PER_PAGE), m))
    for m in range(MAX_PAGES, 0, -1):
        mo = max(1, m // 3)
        if fixed + sum(pages(n, m) for n in cats) + sum(pages(n, mo) for n in others) <= budget:
            return m, mo
    return None


def pop_key(p):
    return (-len(p["offers"]), -(1 if p["img"] else 0), -(1 if R.Site.discount(p) >= 10 else 0), -len(p.get("variants") or []), p["price"])


def facets(items, extra_cats=None, label="Upřesnit"):
    cnt = lambda key: [(k, n) for k, n in Counter(x for p in items for x in p[key]).most_common() if n >= 2]
    bc = Counter(p["brand"] for p in items if p["brand"])
    brands = [(i, b, n) for i, (b, n) in enumerate(bc.most_common(60))]
    sc = Counter(o["shop"] for p in items for o in p["offers"])
    widths = sum(1 for p in items if p["wmin"])
    has = lambda key: sum(1 for p in items if (p.get("dims") or {}).get(key))
    enough = lambda k: k >= max(6, len(items) * 0.15)
    sizes = [(z, n) for z, n in Counter(z for p in items for z in p.get("sizes") or []).most_common(14) if n >= 2]
    seats = sorted(((v, n) for v, n in Counter(p.get("seats") for p in items if p.get("seats")).items() if n >= 2))
    f = {"brand": brands if len(brands) > 1 else [], "shop": sc.most_common(), "colors": cnt("colors"), "mats": cnt("mats")[:14],
         "styles": cnt("styles"), "feats": cnt("feats"), "width": widths >= max(6, len(items) * 0.3),
         "height": enough(has("h")), "depth": enough(has("d")), "sizes": sizes if len(sizes) > 1 else [],
         "shape": cnt("shape"), "seats": seats if len(seats) > 1 else []}
    fx = {}
    for key in X.FACETS:      # category facets (corner side, mattress firmness/type, energy class): shown when enough products say it
        c = Counter(v for p in items for v in (p.get("fx") or {}).get(key, []))
        if len(c) > 1 and enough(sum(1 for p in items if (p.get("fx") or {}).get(key))):
            fx[key] = [(v, n) for v, n in c.most_common() if n >= 2]
    f["fx"] = fx
    if items and sum(1 for p in items if p["cat"] in X.WATCH_CATS) >= len(items) / 2:     # watches: the parameter filters replace the generic ones that say the same
        if "mov" in fx:
            f["feats"] = [(k, n) for k, n in f["feats"] if k not in ("automaticke", "mechanicke", "solarni", "rizene-radiem")]
        if "casemat" in fx or "strap" in fx:
            f["mats"] = []
    if extra_cats:
        f["cats"], f["cats_label"] = extra_cats, label
    return f


def write_json(out, S, key, items):
    items = items[:JSON_ITEMS]
    bc = [b for b, _ in Counter(p["brand"] for p in items if p["brand"]).most_common(60)]
    bidx = {b: i for i, b in enumerate(bc)}
    shops = {o["shop"] for p in items for o in p["offers"][:1]}
    out.write(f"data/l/{key}.json", json.dumps({"b": bc, "s": {sid: S.shop(sid)["name"] for sid in sorted(shops)}, "i": [S.item_json(p, bidx) for p in items]},
                                               ensure_ascii=False, separators=(",", ":")))
    return f"/data/l/{key}.json"


def paged(out, S, path, items, render, group="listings", index=True, per=None, cap=None):
    pages = max(1, min(-(-len(items) // (per or R.PER_PAGE)), cap or MAX_PAGES))
    for k in range(1, pages + 1):
        S.pg = (path, k, pages)
        S.pg_noindex = k == 1 and not index          # thin listing: noindex AND out of the sitemap (they must agree)
        out.page(path if k == 1 else f"{path}strana-{k}/", render(), group if k == 1 else None, index=index if k == 1 else False)
    S.pg = None
    S.pg_noindex = False


def price_stats(items):
    """(entry price, median, highest). The entry price skips a lone outlier: "od 52 Kč" over 1 356 gold earrings is a spare part, not an offer a visitor expects
    (a result that promises a price it does not deliver loses the click and the trust); a minimum under 30 % of the 1st percentile is ignored."""
    ps = sorted(p["price"] for p in items)
    if not ps:
        return 0, 0, 0
    lo = ps[0]
    if len(ps) >= 30:
        p1 = ps[int(len(ps) * 0.01)]
        if lo < 0.3 * p1:          # a few extremes far below the rest of the list (a 52 Kč "gold" earring among 1 356), not a genuine low end
            lo = p1
    return lo, int(statistics.median(ps)), ps[-1]


def cat_name(k):
    return X.TREE[k][0]


def crumbs_for(k):
    """Home > room > category (> subcategory)."""
    chain = [k]
    while X.TREE[chain[0]][1]:
        chain.insert(0, X.TREE[chain[0]][1])
    return [HOME] + [(cat_name(c), f"/{c}/") for c in chain]


# ======================================================================= main

def main():
    import faulthandler
    faulthandler.dump_traceback_later(int(os.environ.get("VT_BUILD_WATCHDOG", "8100")), exit=True)
    t0 = time.time()
    shops = [s for s in json.load(open(APP / "data/shops.json"))["shops"] if s.get("enabled", True)]
    rank = {s["id"]: i for i, s in enumerate(shops)}
    state = C.load_state()
    log("full run: range from fresh feeds" if C.full_mode() else "price run: range frozen at the last weekly run, only prices refreshed")
    offers, dropped = C.load_offers(shops)
    if not offers:
        sys.exit("no offers — refusing to build an empty site")
    log(f"{len(offers)} offers; dropped (not a watch or jewellery / too cheap for the category): {dict(dropped)}")
    products = C.cluster(offers, rank)
    bad = C.sanity(products)
    products = [p for p in products if p["offers"]]
    for p in products:
        p["sub"] = SC.sub_of(p)
    log(f"subcategories: {sum(1 for p in products if p['sub'])} products refined into {len({p['sub'] for p in products if p['sub']})} subcategories (before the cap)")
    keep_slugs = load_keep()
    slug_ids = {sl: pid for pid, sl in state.get("slugs", {}).items()}
    keep_ids = {slug_ids[sl] for sl in keep_slugs if sl in slug_ids}
    # where a URL that is not built tonight should send its visitor: the category it was in (stubs for keep_slugs)
    known_cat = {sl: v[0] for sl, v in state.get("moved", {}).items()}
    known_cat.update({g["slug"]: g["cat"] for g in state.get("gone", {}).values()})
    known_cat.update({g["slug"]: g["cat"] for g in state.get("snap", {}).values()})
    known_cat.update({state["slugs"][p["id"]]: p.get("sub") or p["cat"] for p in products if p["id"] in state.get("slugs", {})})
    offered = {p["id"] for p in products}             # in the feeds tonight, built or not: not "gone"
    products, capped = cap_categories(products, CAT_CAP, PRODUCT_BUDGET, keep_ids)
    log(f"category cap: {sum(capped.values())} products left out in {len(capped)} categories; {len(products)} kept "
        f"({sum(1 for p in products if p['id'] in keep_ids)} of {len(keep_ids)} with Google impressions / 404 hits)")
    new_slugs = C.assign_slugs(products, state)
    C.price_history(products, state)
    present = sorted({o["shop"] for p in products for o in p["offers"]})
    multi = sum(1 for p in products if len(p["offers"]) > 1)
    log(f"{len(products)} products ({multi} in 2+ shops, {sum(1 for p in products if p['variants'])} with variants), {bad} price errors dropped, {new_slugs} new slugs")

    products.sort(key=pop_key)
    for i, p in enumerate(products):
        p["nkey"] = X.slugify(p["name"])
        p["shape"] = X.shapes_of(p["name"] + " " + p.get("dry", ""), p["cat"])
        p["seats"] = X.seats_of(p["name"] + " " + p.get("dry", ""), p["cat"])
        p["fx"] = X.facet_values(p["name"] + " " + p.get("dry", "") + " " + p["desc"][:700], p["cat"], p.get("prm"))
        p["page"] = not MAX_PRODUCTS or i < MAX_PRODUCTS
        p["index"] = len(p["offers"]) > 1 or len(p["desc"]) >= 120 or bool(p["variants"])
    name_count = Counter(p["nkey"] for p in products)
    title_count = Counter(title_core(p, 68 - len(SUFFIX)) for p in products)    # shortened names collide too (SEO lint 19. 11.: 469)
    for p in products:
        p["dup"] = name_count[p["nkey"]] > 1 or title_count[title_core(p, 68 - len(SUFFIX))] > 1
    gone = C.gone_products(products, state, state.get("snap", {}), offered)
    products = [p for p in products if p["page"]]      # staging cap: listings must not link pages that are not built
    go_tpl, _go_stats = GL.local_go(products)

    shop_meta = {s["id"]: {"name": s["name"], "color": s.get("color", "#888"), "domain": s["domain"],
                           **({"logo": s["logo"], "lw": s["lw"], "lh": s["lh"]} if s.get("logo") else {})} for s in shops}
    stats = {"products": len(products), "shops": len(present), "offers": sum(len(p["offers"]) for p in products), "updated": TODAY_CZ}

    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir()
    out = Out(state)
    for f in (APP / "static").rglob("*"):
        if f.is_file():
            rel = f.relative_to(APP / "static").as_posix()
            if rel not in ("assets/site.css", "assets/app.js"):
                out.write(rel, f.read_bytes())
    css = (APP / "static/assets/site.css").read_bytes()
    js = (APP / "static/assets/app.js").read_bytes()
    css_name = f"site.{hashlib.md5(css).hexdigest()[:8]}.css"
    js_name = f"app.{hashlib.md5(js).hexdigest()[:8]}.js"
    out.write("assets/" + css_name, css)
    out.write("assets/" + js_name, js)
    # earlier CSS/JS stay online: HTML cached in browsers or at the edge keeps its styles after a deploy (12. 11. 2026)
    keep = state.setdefault("assets", {})
    for name, data in ((css_name, css), (js_name, js)):
        keep.setdefault(name, {"day": DAY, "b64": base64.b64encode(data).decode()})
    for kind in ("site.", "app."):
        old = sorted((n for n in keep if n.startswith(kind)), key=lambda n: keep[n]["day"])
        for n in old[:-4]:
            keep.pop(n)
    for name, rec in keep.items():
        if name not in (css_name, js_name) and not (DIST / "assets" / name).exists():
            out.write("assets/" + name, base64.b64decode(rec["b64"]))
    S = R.Site(BASE, ENV, GA4, css_name, js_name, shop_meta, stats)
    GL.write_go(out, go_tpl, shop_meta)

    # ---------------- groupings
    by_cat, by_room, by_brand = defaultdict(list), defaultdict(list), defaultdict(list)
    for p in products:
        by_cat[p["cat"]].append(p)
        if p.get("sub"):
            by_cat[p["sub"]].append(p)        # the category keeps its products; the subcategory lists its own share
        by_room[X.TREE[p["cat"]][1]].append(p)
        if p["brand"]:
            by_brand[X.slugify(p["brand"])].append(p)
    S.cat_ok = {k for k in by_cat if len(by_cat[k]) >= MIN_CAT}
    S.nav_ok = {X.CATS[k][1] for k in S.cat_ok if k in X.CATS}
    S.subs_of = defaultdict(list)             # public subcategories of each category, biggest first
    for k in sorted((k for k in S.cat_ok if k in SC.SUBCATS), key=lambda k: -len(by_cat[k])):
        S.subs_of[SC.SUB_PARENT[k]].append(k)
    brand_name = {b: Counter(p["brand"] for p in ps).most_common(1)[0][0] for b, ps in by_brand.items()}
    brand_pages = {b: ps for b, ps in by_brand.items() if len(ps) >= 6 and b and b not in X.TREE}
    S.ctx = {"by_cat": by_cat, "brands": brand_pages, "brand_name": brand_name}

    S.superseded = {SC.SUPERSEDES[k]: f"/{k}/" for k in SC.SUPERSEDES if k in S.cat_ok}   # old family landing -> its subcategory
    reserved = ({f"/{k}/" for k in X.TREE if k not in SC.SUBCATS or k in S.cat_ok}   # a public subcategory takes over a phrase landing with its slug
                | set(S.superseded) | {f"/znacky/{b}/" for b in brand_pages}
                | {f"/obchody/{s['id']}/" for s in shops}
                | {"/", "/kategorie/", "/znacky/", "/slevy/", "/obchody/", "/jak-srovnavame/", "/hledat/", "/poradna/", "/kontakt/", "/ochrana-osobnich-udaju/"})
    landings, ldropped = LD.plan(products, reserved)
    # ---------------- main Worker budget: pagination depth (and, if needed, thin landings / brands) so it fits 20 000 files
    n_sale = sum(1 for p in products if R.Site.discount(p) >= 10)
    shop_n = Counter(sid for p in products for sid in {o["shop"] for o in p["offers"]})
    guides_n = len(list((APP / "content/guides").glob("*.json")))
    fixed = (out.files + guides_n + -(-guides_n // BLOG_PER_PAGE) + 3 * len(list((APP / "content/studies").glob("*.json"))) + 60
             + len(by_brand) // 2000 + 1)            # static, assets, /go/, guides, studies, home/static pages, 404, sitemaps
    cats_n = ([len(by_room[r]) for r in X.TOP if by_room.get(r)] + [len(by_cat[k]) for k in X.CATS if by_cat.get(k)]
              + [len(by_cat[k]) for k in SC.SUBCATS if k in S.cat_ok])
    drop_order = ([("l", L["path"], L["n"]) for L in sorted(landings, key=lambda L: L["n"]) if not L["index"]]
                  + [("b", b, len(ps)) for b, ps in sorted(brand_pages.items(), key=lambda kv: len(kv[1])) if len(ps) < 12]
                  + [("l", L["path"], L["n"]) for L in sorted(landings, key=lambda L: L["n"]) if L["index"]])
    dropped_l, dropped_b = set(), set()
    while True:
        others_n = ([len(L["items"]) for L in landings if L["path"] not in dropped_l]
                    + [len(ps) for b, ps in brand_pages.items() if b not in dropped_b] + [n_sale] * bool(n_sale) + list(shop_n.values()))
        pg = plan_listings(fixed, cats_n, others_n, MAIN_BUDGET)
        if (pg and pg[0] >= 3) or not drop_order:
            break
        for kind, key, _ in drop_order[:max(20, len(drop_order) // 20)]:
            (dropped_l if kind == "l" else dropped_b).add(key)
        drop_order = drop_order[max(20, len(drop_order) // 20):]
    if not pg:
        sys.exit("main Worker budget: even one page per listing does not fit - lower VT_PRODUCT_BUDGET")
    landings = [L for L in landings if L["path"] not in dropped_l]
    for b in dropped_b:
        brand_pages.pop(b)
    PG_CAT, PG_OTHER = pg
    log(f"main budget {MAIN_BUDGET}: categories up to {PG_CAT} pages, other listings up to {PG_OTHER}; "
        f"dropped {len(dropped_l)} landings and {len(dropped_b)} brand pages")
    S.landings = {L["path"]: L for L in landings}
    S.kids = LD.kids_map(landings)
    S.hub_ok = {path.strip("/") for path in S.landings if path.strip("/") in R.NAV_HUBS}       # watch-type pages that exist (menu items)
    for old_slug, new_slug in (("elegantni", "klasicke"),):         # 11/2026: watches say "klasické" (Kenny); the first URLs go to the new ones
        for cat in X.WATCH_CATS:
            if f"/{cat}/{new_slug}/" in S.landings:
                S.superseded[f"/{cat}/{old_slug}/"] = f"/{cat}/{new_slug}/"
        if f"/{new_slug}-hodinky/" in S.landings:
            S.superseded[f"/{old_slug}-hodinky/"] = f"/{new_slug}-hodinky/"
    def _fl(cands):
        out = []
        for path, label in cands:
            ok = (path in S.landings) or (path.startswith("/znacky/") and path.split("/")[2] in S.ctx["brands"])
            if ok:
                out.append((path, label))
        return out
    # sitewide links to the pages people search most (Google Ads CZ 11/2026): brands and hubs for watches, brands and materials for jewellery
    S.footer_links = _fl([("/g-shock-hodinky/", "G-Shock hodinky"), ("/znacky/casio/", "Hodinky Casio"), ("/znacky/tissot/", "Hodinky Tissot"), ("/znacky/seiko/", "Hodinky Seiko"),
                          ("/znacky/prim/", "Hodinky Prim"), ("/automaticke-hodinky/", "Automatické hodinky"), ("/hodinky-s-chronografem/", "Hodinky s chronografem"),
                          ("/potapecske-hodinky/", "Potápěčské hodinky"), ("/svycarske-hodinky/", "Švýcarské hodinky"), ("/zlate-hodinky/", "Zlaté hodinky"), ("/levne-hodinky/", "Levné hodinky")])
    S.footer_links_j = _fl([("/naramky/pandora/", "Pandora náramky"), ("/privesky/pandora/", "Pandora přívěsky"), ("/znacky/swarovski/", "Šperky Swarovski"), ("/znacky/tous/", "Šperky Tous"),
                            ("/nausnice/ze-zlata/", "Zlaté náušnice"), ("/nausnice/ze-stribra/", "Stříbrné náušnice"), ("/prsteny/ze-zlata/", "Zlaté prsteny"), ("/retizky/ze-zlata/", "Zlaté řetízky"),
                            ("/bizuterie/", "Bižuterie"), ("/tenisove-naramky/", "Tenisové náramky")])
    S.rev_land = defaultdict(list)      # product id -> the specific pages it belongs to (series, brand hubs, facet hubs), smallest first: product pages link to them
    for L in landings:
        if (L["group"] == "gap-hodinky" or L["group"].startswith("hub-")) and L["n"] <= 3000:
            for q in L["items"]:
                S.rev_land[q["id"]].append((L["n"], L["path"], L["h1"]))
    guides = sorted(LD.load_guides(), key=lambda g: g["date"], reverse=True)      # newest first on /poradna/ and the home page
    S.guides = {f"/poradna/{g['slug']}/": g for g in guides}
    S.has_guides = bool(guides)
    S.guide_links = defaultdict(list)
    for g in guides:
        for rel in g.get("related", []):
            S.guide_links[rel].append((f"/poradna/{g['slug']}/", g["h1"], 0))
    (APP / "data/state").mkdir(parents=True, exist_ok=True)
    (APP / "data/state/landings.tsv").write_text("\n".join(f"{L['path']}\t{L['n']}\t{'index' if L['index'] else 'noindex'}\t{L['group']}\t{L['lo']}" for L in landings))
    log(f"landings: {len(landings)} pages ({sum(1 for L in landings if L['index'])} indexable), dropped {ldropped}")

    # ---------------- product pages
    for p in products:
        if p["page"]:
            out.page(f"/produkt/{p['slug']}/", product_page(S, p), "products", index=p["index"])
    log(f"product pages done ({time.time() - t0:.0f}s)")

    # ---------------- rooms and categories
    for room in X.TOP:
        items = sorted(by_room.get(room, []), key=pop_key)
        if not items:
            continue
        subs = [(k, by_cat[k]) for k in X.CATS if X.CATS[k][1] == room and k in S.cat_ok]
        j = write_json(out, S, room, items)      # built even when thin: category breadcrumbs link it (noindex until it has public categories)
        paged(out, S, f"/{room}/", items, lambda: room_page(S, room, items, subs, j), "listings", index=room in S.nav_ok, cap=PG_CAT)
    for k in X.CATS:
        ps = sorted(by_cat.get(k, []), key=pop_key)
        if not ps:
            continue
        j = write_json(out, S, k, ps)
        paged(out, S, f"/{k}/", ps, lambda: category_page(S, k, ps, j), "listings", index=k in S.cat_ok, cap=PG_CAT)
    for k in SC.SUBCATS:
        if k not in S.cat_ok:
            continue
        ps = sorted(by_cat[k], key=pop_key)
        j = write_json(out, S, k, ps)
        paged(out, S, f"/{k}/", ps, lambda: category_page(S, k, ps, j), "listings", index=True, cap=PG_CAT)

    # ---------------- landings (facets, hubs, hand-written)
    for L in landings:
        ps = sorted(L["items"], key=pop_key)
        j = write_json(out, S, "x-" + L["slug"].replace("/", "-"), ps)
        paged(out, S, L["path"], ps, lambda: landing_page(S, L, ps, j), "landings", index=L["index"], cap=PG_OTHER)

    # ---------------- brands, sale
    for b, ps in brand_pages.items():
        ps = sorted(ps, key=pop_key)
        j = write_json(out, S, f"z-{b}", ps)
        paged(out, S, f"/znacky/{b}/", ps, lambda: brand_page(S, b, ps, j), "listings", index=len(ps) >= 12, cap=PG_OTHER)
    out.page("/znacky/", brands_index(S, brand_pages, brand_name), "pages")
    sale = sorted([p for p in products if R.Site.discount(p) >= 10], key=lambda p: -R.Site.discount(p))
    if sale:
        j = write_json(out, S, "slevy", sale)
        paged(out, S, "/slevy/", sale, lambda: sale_page(S, sale, j), "pages", cap=PG_OTHER)

    # ---------------- guides
    for path, g in S.guides.items():
        out.page(path, guide_page(S, g, LD.guide_picks(products, g)), "guides")
    if S.guides:
        paged(out, S, "/poradna/", list(S.guides.items()), lambda: guides_index(S, S.guides), "pages", per=BLOG_PER_PAGE)

    # ---------------- static pages, search, home, 404
    out.page("/kategorie/", categories_index(S, by_room, by_cat), "pages")
    by_shop = defaultdict(list)
    for p in products:
        for sid in {o["shop"] for o in p["offers"]}:
            by_shop[sid].append(p)
    S.shop_pages = {sid for sid, ps in by_shop.items() if ps}
    for s in shops:
        ps = sorted(by_shop.get(s["id"], []), key=pop_key)
        if not ps:
            continue
        j = write_json(out, S, f"o-{s['id']}", ps)
        paged(out, S, f"/obchody/{s['id']}/", ps, lambda: shop_page(S, s, ps, j), "listings", index=len(ps) >= 12, cap=PG_OTHER)
    out.page("/obchody/", shops_page(S, shops, present, products), "pages")
    out.page("/jak-srovnavame/", about_page(S, present), "pages")
    out.page("/kontakt/", contact_page(S), "pages")
    out.page("/ochrana-osobnich-udaju/", privacy_page(S), "pages")
    out.page("/hledat/", search_page(S), None, index=False)
    out.page("/", home_page(S, products, by_room, by_cat, sale), "pages")
    out.write("404.html", S.layout("/404/", "Stránka nenalezena" + SUFFIX, "Tahle stránka neexistuje.",
                                   '<div class="e404"><div><p class="eyebrow">404</p><h1>Tahle vteřina už uplynula.</h1><p class="lead">Kus mohl zmizet z nabídky obchodů, nebo vedla stará adresa. '
                                   'Zkuste ho vyhledat nahoře, nebo začněte <a class="lnk" href="/">na úvodní stránce</a>.</p>'
                                   '<p><a class="btn" href="/kategorie/">Všechny kategorie</a></p><div id="nf-sugg" class="nf-sugg" hidden></div></div><img src="/img/ic/hodinky.webp" alt="" width="192" height="192"></div>', noindex=True))
    write_search(out, products, by_room, by_cat, brand_pages, brand_name, landings)
    stubs = redirect_stubs(out, S, keep_slugs, known_cat, gone)
    log(f"redirect stubs: {stubs} product URLs with Google impressions / 404 hits that are not built -> their category (cap {STUB_CAP})")
    out.write("_redirects", redirects_file(out.seen, S.superseded))

    # ---------------- sitemaps, robots, headers
    sm = []
    pic = {f"/produkt/{p['slug']}/": p["img"] for p in products if p.get("img", "").startswith("https://")}
    for group, paths in out.sitemap.items():
        for i in range(0, len(paths), 40000):
            name = f"sitemap-{group}-{i // 40000 + 1}.xml"
            body = "".join(f"<url><loc>{BASE}{p}</loc><lastmod>{state['lastmod'].get(p, TODAY.isoformat())}</lastmod>"
                           + (f"<image:image><image:loc>{E(pic[p])}</image:loc></image:image>" if p in pic else "") + "</url>" for p in paths[i:i + 40000])
            out.write(name, '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
                            f'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">{body}</urlset>')
            sm.append(name)
    out.write("sitemap_index.xml", '<?xml version="1.0" encoding="UTF-8"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
              + "".join(f"<sitemap><loc>{BASE}/{n}</loc><lastmod>{TODAY.isoformat()}</lastmod></sitemap>" for n in sm) + "</sitemapindex>")
    if ENV == "production":
        out.write("robots.txt", f"User-agent: *\nDisallow: /data/\nDisallow: /hledat/\nDisallow: /go/\n\nSitemap: {BASE}/sitemap_index.xml\n")
        out.write("llms.txt", llms_txt(stats, by_room))
    else:
        out.write("robots.txt", "User-agent: *\nDisallow: /\n")
    out.write(".well-known/security.txt", f"Contact: mailto:{R.OPERATOR['email']}\nExpires: {TODAY.year + 1}-12-31T00:00:00.000Z\nPreferred-Languages: cs, en\nCanonical: {BASE}/.well-known/security.txt\n")
    noidx = "" if ENV == "production" else "  X-Robots-Tag: noindex\n"
    sec = ("  X-Content-Type-Options: nosniff\n  Referrer-Policy: strict-origin-when-cross-origin\n"
           "  Strict-Transport-Security: max-age=63072000; includeSubDomains; preload\n  X-Frame-Options: DENY\n"
           "  Cross-Origin-Opener-Policy: same-origin\n  Cross-Origin-Resource-Policy: same-site\n  X-Permitted-Cross-Domain-Policies: none\n"
           "  Permissions-Policy: accelerometer=(), autoplay=(), camera=(), display-capture=(), geolocation=(), gyroscope=(), magnetometer=(), microphone=(), "
           "midi=(), payment=(), usb=(), xr-spatial-tracking=(), interest-cohort=()\n")
    # img-src: only the hosts our pages really load pictures from (shop CDNs, their originals as the fallback, wsrv.nl).
    # GTM can inject any tag, so with a GTM container (or an implausible host list) it stays the generic https:.
    hosts = sorted({R.img_host(v) for p in products for u in [p["img"], *p["imgs"]] if u for v in (u, R.img_url(u, "card"), R.img_url(u, "main"))} - {""})
    if GA4:
        hosts += ["https://*.google-analytics.com", "https://*.googletagmanager.com", "https://*.g.doubleclick.net", "https://www.google.com", "https://www.google.cz"]
    img_src = "https:" if (GA4.startswith("GTM-") or not hosts or len(hosts) > 80) else " ".join(hosts)
    log(f"CSP img-src: {len(hosts)} hosts")
    csp = ("  Content-Security-Policy: default-src 'none'; img-src 'self' data: " + img_src + "; "
           "script-src 'self' 'inline-speculation-rules' https://www.googletagmanager.com " + " ".join(f"'sha256-{h}'" for h in sorted(out.script_hashes)) + "; "
           "connect-src 'self' https://*.googletagmanager.com https://*.google-analytics.com https://*.analytics.google.com; style-src 'self' 'unsafe-inline'; "
           "font-src 'self'; manifest-src 'self'; object-src 'none'; frame-src 'none'; worker-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
           "upgrade-insecure-requests\n")
    preload = f"  Link: </assets/{css_name}>; rel=preload; as=style, </fonts/bodoni-cs.woff2>; rel=preload; as=font; type=font/woff2; crossorigin, </fonts/hanken-cs.woff2>; rel=preload; as=font; type=font/woff2; crossorigin\n"
    html_cache = "  Cache-Control: public, max-age=300, stale-while-revalidate=3600\n"   # a stale page lives an hour at most
    out.write("_headers", "/assets/*\n  Cache-Control: public, max-age=31536000, immutable\n/fonts/*\n  Cache-Control: public, max-age=31536000, immutable\n"
              "/data/*\n  Cache-Control: public, max-age=3600\n  X-Robots-Tag: noindex\n"
              "/img/*\n  Cache-Control: public, max-age=604800, stale-while-revalidate=2592000\n"
              "/favicon*\n  Cache-Control: public, max-age=604800\n"
              "/*.xml\n  Cache-Control: public, max-age=3600\n"
              "/go/*\n  X-Robots-Tag: noindex, nofollow\n"
              "/\n" + html_cache + preload + "/*/\n" + html_cache + preload +
              "/*\n" + sec + csp + noidx)
    if INDEXNOW_KEY:
        out.write(f"{INDEXNOW_KEY}.txt", INDEXNOW_KEY)

    unlink_missing(out.seen)
    for k in list(out.hashes):
        if k not in out.seen:
            out.hashes.pop(k, None)
            out.lastmod.pop(k, None)
    C.save_state(state)
    (APP / "data/state/changed.txt").write_text("\n".join(out.changed))
    report = {"at": time.strftime("%Y-%m-%d %H:%M"), "env": ENV, "files": out.files, "offers": len(offers), "products": len(products), "multi_shop": multi,
              "with_variants": sum(1 for p in products if p["variants"]), "product_pages": sum(1 for p in products if p["page"]),
              "indexable_products": sum(1 for p in products if p["page"] and p["index"]), "gone_pages": len(gone), "categories": len(by_cat),
              "landings": len(landings), "brands": len(brand_pages), "changed": len(out.changed), "shops": present,
              "per_shop": dict(Counter(o["shop"] for p in products for o in p["offers"])), "per_cat": dict(Counter(p["cat"] for p in products).most_common()),
              "with_width": sum(1 for p in products if p["wmin"]), "dropped": dict(dropped), "categorisation": dict(C.STATS),
              "redirect_stubs": stubs, "files_main": sum(1 for f in DIST.rglob("*") if f.is_file() and f.relative_to(DIST).parts[0] not in ("produkt", "data")),
              "files_produkt": sum(1 for f in (DIST / "produkt").rglob("*") if f.is_file()), "files_data": sum(1 for f in (DIST / "data").rglob("*") if f.is_file()),
              "pages_cat": PG_CAT, "pages_other": PG_OTHER, "public_categories": len(S.cat_ok), "departments": len(S.nav_ok), "capped": capped, "shop_pages": len(S.shop_pages)}
    json.dump(report, open(APP / "data/state/build-report.json", "w"), indent=1, ensure_ascii=False)
    log(json.dumps({k: v for k, v in report.items() if k not in ("per_cat",)}, ensure_ascii=False))
    log(f"built {out.files} files in {time.time() - t0:.0f}s")


def stub_target(cat, slug, seen):
    """The nearest built listing for a dead product: its (sub)category, else the parent category / room; a category that
    is gone from the taxonomy is re-derived from the slug words. Never the home page: the last resort is /kategorie/."""
    k = cat if cat in X.TREE else X.classify({"t": slug.replace("-", " ")})
    while k and k in X.TREE:
        if f"/{k}/" in seen:
            return f"/{k}/", cat_name(k)
        k = SC.SUB_PARENT.get(k) or X.TREE[k][1]
    return "/kategorie/", "Všechny kategorie"


def redirect_stub(to, name):
    """Instant meta refresh = a permanent redirect for Google; canonical to the target, noindex, no script (CSP hashes)."""
    return ('<!doctype html><html lang="cs"><head><meta charset="utf-8"><title>Přesunuto' + SUFFIX + '</title><meta name="robots" content="noindex">'
            f'<link rel="canonical" href="{E(BASE + to)}"><meta http-equiv="refresh" content="0;url={E(to)}"></head>'
            f'<body><p>Tenhle kus už v nabídce není. Pokračujte na <a href="{E(to)}">{E(name)}</a>.</p></body></html>')


def redirect_stubs(out, S, keep_slugs, known_cat, gone):
    """Product URLs worth a file although tonight's build has no page for them (Workers Free, 22. 12. 2026: files are
    the budget): only slugs from data/keep-urls.txt (Google impressions, 404 hits; most valuable first), at most STUB_CAP.
    A product gone less than GONE_DAYS ago keeps its "momentálně nedostupné" page, any other one becomes a tiny redirect
    page to its category (Kenny 22. 12.: a dead product goes to its category). Categories: last build, gone/moved state,
    data/gone-legacy.tsv (old URLs from the 404 logs), else re-derived from the slug words. Every other dead product URL
    answers the 404 page, whose script sends the visitor to the nearest category by the words of the slug (r404.json).
    Not in sitemaps or listings; deploy.py shards them with the other /produkt/ pages."""
    legacy = APP / "data/gone-legacy.tsv"
    rows = [l.split("\t") for l in legacy.read_text().splitlines() if l.strip() and not l.startswith("#")] if legacy.exists() else []
    cats = {r[0]: r[1] for r in rows if len(r) >= 2}
    cats.update(known_cat)
    gone_by_slug = {g["slug"]: g for g in gone.values()}
    n = 0
    for slug in keep_slugs:
        path = f"/produkt/{slug}/"
        if n >= STUB_CAP:
            break
        if path in out.seen or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,200}", slug):
            continue
        if slug in gone_by_slug:
            out.page(path, gone_page(S, gone_by_slug[slug]), None, index=False)
        else:
            out.seen.add(path)
            out.write(path + "index.html", redirect_stub(*stub_target(cats.get(slug, ""), slug, out.seen)))
        n += 1
    return n


def unlink_missing(seen):
    """Hand-written texts may link a page that this build does not have (too few products today): keep the words, drop the link."""
    rx = re.compile(r'<a href="(/[^"#?]*)">(.*?)</a>')
    fixed = 0
    for f in DIST.rglob("index.html"):
        if f.parts[len(DIST.parts)] == "produkt":
            continue
        html = f.read_text()
        if 'class="prose"' not in html and 'class="faq"' not in html:
            continue
        fix = lambda part: rx.sub(lambda m: m.group(0) if (m.group(1) in seen or not m.group(1).endswith("/") or m.group(1) == "/") else m.group(2), part.group(0))
        new = re.sub(r'<div class="prose">.*?</div><!--/prose-->|<div class="prose"[^>]*>.*?</div>|<section class="faq">.*?</section>', fix, html, flags=re.S)
        if new != html:
            f.write_text(new)
            fixed += 1
    log(f"texts: removed dead internal links on {fixed} pages")


# ======================================================================= page builders

def offer_rows(S, offers, best_price, label=None):
    rows = []
    n = len(offers)
    for i, o in enumerate(offers):
        m = S.shop(o["shop"])
        was = f'<s>{R.kc(o["was"])}</s>' if o.get("was") and o["was"] > o["price"] else ""
        diff = f'<small>o {R.kc(o["price"] - best_price)} dráž</small>' if o["price"] > best_price else '<small>nejlepší cena</small>' if n > 1 else ""
        rows.append(f'<li class="ticket{" best1" if i == 0 and n > 1 else ""}"><span class="stripe" style="background:{m["color"]}"></span>'
                    f'<span class="sname">{R.shop_logo(m)}<span class="stxt"><b>{E(m["name"])}</b>{diff}</span></span>'
                    f'<span class="tprice">{was}{R.kc(o["price"])}</span><a class="btn{" btn--g" if i else ""}" href="{E(o["go"])}" {S.go_attrs(o["shop"])}>Do obchodu</a></li>')
    return "".join(rows)


def title_core(p, room):
    """Product <title> without the site name: "<name> – od 1 487 Kč" (the price is what a shopper compares in the result list), the name shortened from the middle to fit."""
    tail = f" – od {R.kc(p['price'])}" if len(p["offers"]) > 1 else f" – {R.kc(p['price'])}"
    name = p["name"] if len(p["name"]) + len(tail) <= room else R.shorten_mid(p["name"], max(12, room - len(tail)))
    return name + tail


def product_page(S, p):
    k = p["cat"]
    if p.get("sub") in S.cat_ok:
        k = p["sub"]
    n = len(p["offers"])
    var = p.get("variants") or []
    best = p["offers"][0]
    bs = S.shop(best["shop"])
    mpn_code = re.sub(r"[^A-Za-z0-9]", "", p.get("mpn") or "")[-8:]
    code = mpn_code or re.sub(r"\D", "", p["ean"])[-4:] or re.sub(r"[^a-z0-9]", "", p["slug"])[-6:]      # the model code tells two near-identical titles apart better than a slug tail
    uniq = f" (kód {code})" if p.get("dup") else ""
    title = title_core(p, 68 - len(SUFFIX) - len(uniq)) + uniq + SUFFIX
    sl = X.size_label(p["dims"])
    desc = (f"{p['name']}: {'od ' + R.kc(p['price']) + ' v ' + str(n) + ' obchodech' if n > 1 else 'cena ' + R.kc(p['price']) + ' v obchodě ' + bs['name']}"
            f"{', ' + sl if sl else ''}{', ' + str(len(var)) + ' variant' if len(var) > 1 else ''}. Porovnejte nabídky a kupte přímo v e‑shopu.")
    imgs = [p["img"]] + p["imgs"] if p["img"] else p["imgs"]
    imgs = [u for u in imgs if u][:7]
    orig_imgs = imgs      # structured data, og:image and the image sitemap name the shop's own full-size pictures
    thumb_srcs = [R.img_url(u, "thumb") for u in imgs]
    imgs = [R.img_url(u, "main") for u in imgs]
    main_img = E(imgs[0]) if imgs else "/img/ui/placeholder.svg"
    thumbs = "".join(f'<button type="button" data-src="{E(u)}"{" class=on" if i == 0 else ""} aria-label="Obrázek {i + 1}"><img src="{E(thumb_srcs[i])}" alt="" loading="lazy" referrerpolicy="no-referrer" width="64" height="64"></button>'
                     for i, u in enumerate(imgs)) if len(imgs) > 1 else ""
    main_ss = R.img_srcset(orig_imgs[0], "main") if imgs else ""
    ss_attr = f' srcset="{E(main_ss)}" sizes="{R.MAIN_SIZES}"' if main_ss else ""
    gal = f'<div class="gal"><div class="gal__main"><img id="gmain" src="{main_img}"{ss_attr} alt="{E(p["name"])}" referrerpolicy="no-referrer" width="640" height="640" fetchpriority="high"></div><div class="thumbs">{thumbs}</div></div>'

    meta = []
    if p["brand"] and X.slugify(p["brand"]) in S.ctx["brands"]:
        meta.append(f'<a href="/znacky/{X.slugify(p["brand"])}/">{E(p["brand"])}</a>')
    elif p["brand"]:
        meta.append(f"<span>{E(p['brand'])}</span>")
    bc_path = f"/{p['cat']}/{X.slugify(p['brand'])}/" if p["brand"] else ""
    if bc_path in S.landings:
        meta.append(f'<a href="{bc_path}">{E(S.landings[bc_path]["h1"])}</a>')           # "Pánské hodinky Casio": the page this product belongs to under its brand
    meta.append(f'<a href="/{k}/">{E(cat_name(k))}</a>')
    for _, path_, h1_ in sorted(S.rev_land.get(p["id"], []))[:2]:                         # series and hubs ("G-Shock GA-2100", "Quartz hodinky")
        meta.append(f'<a href="{path_}">{E(h1_)}</a>')
    for key, names, slugs in (("styles", X.STYLE_NAME, LD.STYLE_SLUG), ("mats", X.MATERIAL_NAME, LD.MAT_SLUG), ("colors", X.COLOR_NAME, LD.COLOR_SLUG)):
        for v in p[key][:2]:
            path = f"/{p['cat']}/{slugs[v]}/"
            meta.append(f'<a href="{path}">{E(names[v])}</a>' if path in S.landings else f"<span>{E(names[v])}</span>")

    low = ""
    if p["since"] <= DAY - 7:
        low = (f'<p class="low">Nejnižší cena, jakou jsme za posledních 30 dní viděli.</p>' if p["price"] <= p["low30"]
               else f'<p>Nejnižší cena za posledních 30 dní u nás: <b>{R.kc(p["low30"])}</b>.</p>')
    else:
        sd = date.fromordinal(p["since"])
        low = f'<p class="muted">Cenu sledujeme od {sd.day}. {sd.month}. {sd.year}.</p>'
    who = f"Nejlevněji v obchodě {E(bs['name'])}" if n > 1 else f"V obchodě {E(bs['name'])}"
    if len(var) > 1:
        who += f" · {len(var)} {R.plural(len(var), 'varianta', 'varianty', 'variant')}"
    bestbox = (f'<div class="best"><div class="best__top">{S.tag(p["price"], "od" if (n > 1 or len(var) > 1) else "", big=True, was=best.get("was") or 0)}<div class="best__who">{who}</div>'
               f'<a class="btn btn--lg btn--cta" href="{E(best["go"])}" {S.go_attrs(best["shop"])}>Do obchodu</a></div>{low}</div>')

    fit = ""
    if p["wmin"] and p["cat"] in X.WATCH_CATS:
        fit = (f'<div class="wristbox" data-w="{p["wmin"]:g}"><label for="wrist">{R.RULER_ICON}<b>Sedí mi na zápěstí?</b> Obvod zápěstí</label>'
               f'<input id="wrist" type="number" min="12" max="25" step="0.5" inputmode="decimal" placeholder="např. 17"><span>cm</span><output id="wristout" aria-live="polite"></output>'
               '<p class="wrist-tip">Zápěstí změřte krejčovským metrem nebo proužkem papíru v místě, kde budou hodinky ležet, těsně u zápěstní kůstky.</p></div>')
    dimfig = R.dims_svg(p["dims"])

    if len(var) > 1:
        vrows = []
        for v in var[:80]:
            o = v["offers"][0]
            m = S.shop(o["shop"])
            vrows.append(f'<li class="ticket"><span class="stripe" style="background:{m["color"]}"></span><span class="sname"><b>{E(v["label"])}</b><small>{E(m["name"])}'
                         f'{" a další " + str(len(v["offers"]) - 1) if len(v["offers"]) > 1 else ""}</small></span><span class="tprice">{R.kc(v["price"])}</span>'
                         f'<a class="btn btn--g" href="{E(o["go"])}" {S.go_attrs(o["shop"])}>Do obchodu</a></li>')
        more = f'<button class="more" type="button" data-more="vlist">Všech {len(var)} variant</button>' if len(var) > 8 else ""
        offers_html = f'<h2 id="nabidky">Varianty a ceny</h2><ul class="offers clampl" id="vlist">{"".join(vrows)}</ul>{more}'
        if n > 1:
            offers_html += f'<h2>Nejlevněji podle obchodu</h2><ul class="offers">{offer_rows(S, p["offers"], p["price"])}</ul>'
    else:
        offers_html = f'<h2 id="nabidky">{"Ceny v obchodech" if n > 1 else "Kde koupit"}</h2><ul class="offers">{offer_rows(S, p["offers"], p["price"])}</ul>'

    spec = [("Značka", E(p["brand"]) if p["brand"] else "neuvedena"), ("Kategorie", f'<a href="/{k}/">{E(cat_name(k))}</a>')]
    if p["dims"].get("w"):
        spec.append(("Průměr pouzdra", E(X.cz(p["dims"]["w"])) + " mm"))
    if p["sizes"] and len(p["sizes"]) > 1:
        spec.append(("Dostupné velikosti", ", ".join(sorted(p["sizes"], key=int)[:16]) + " (obvod v mm)"))
    elif p["dims"].get("size"):
        spec.append(("Velikost", E(p["dims"]["size"]) + " (obvod v mm)"))
    for key, vals in (p.get("fx") or {}).items():
        spec.append((X.FACETS[key][0], ", ".join(X.FACET_VALUE[key][v] for v in vals)))
    if p["mats"]:
        spec.append(("Materiál", ", ".join(X.MATERIAL_NAME[m] for m in p["mats"])))
    if p["colors"]:
        spec.append(("Barva", ", ".join(X.COLOR_NAME[c] for c in p["colors"])))
    if p["styles"]:
        spec.append(("Styl", ", ".join(X.STYLE_NAME[s] for s in p["styles"])))
    if p["feats"]:
        spec.append(("Vlastnosti", ", ".join(X.FEATURE_NAME[f] for f in p["feats"])))
    if p["ean"]:
        spec.append(("EAN", p["ean"]))
    spec.append(("Počet obchodů", str(n)))
    spec_html = '<h2>Parametry</h2><table class="spec">' + "".join(f"<tr><th>{a}</th><td>{b}</td></tr>" for a, b in spec) + "</table>"
    desc_html = ""
    if len(p["desc"]) > 40:
        desc_html = f'<h2>Popis</h2><div class="desc clamp" id="desc">{E(p["desc"])}</div><button class="more" type="button" data-more="desc">Celý popis</button><p class="disc">Popis převzatý od obchodu.</p>'
    hist = R.svg_history(p["hist"], DAY)
    hist_html = f"<h2>Vývoj ceny</h2>{hist}<p class=\"disc\">Nejnižší cena napříč obchody, jak jsme ji zaznamenali my.</p>" if hist else ""

    sim = [q for q in S.ctx["by_cat"].get(k, []) if q is not p and q["page"] and q["nkey"] != p["nkey"]][:600]
    st = set(p["styles"]) | set(p["mats"][:1])
    sim = sorted(sim, key=lambda q: (abs(q["price"] - p["price"]) / max(p["price"], 1) - 0.25 * len(st & (set(q["styles"]) | set(q["mats"][:1]))) - 0.1 * len(q["offers"])))[:8]
    sim_html = f'<section class="sec"><div class="sec__h"><h2>Podobné kusy</h2><a href="/{k}/">Celá kategorie →</a></div>{S.grid(sim)}</section>' if sim else ""

    ld = {"@context": "https://schema.org", "@type": "Product", "name": p["name"], "image": orig_imgs[:3] or None, "url": S.url(f"/produkt/{p['slug']}/"),
          "description": ld_text(p["desc"])[:300] or p["name"], "category": cat_name(k),
          "offers": {"@type": "AggregateOffer", "priceCurrency": "CZK", "lowPrice": p["price"], "highPrice": max(o["price"] for o in p["offers"]),
                     "offerCount": max(n, len(var)), "availability": "https://schema.org/InStock"}}
    if p["brand"]:
        ld["brand"] = {"@type": "Brand", "name": p["brand"]}
    if p["ean"] and len(p["ean"]) == 13:
        ld["gtin13"] = p["ean"]
    if p.get("mpn") and re.fullmatch(r"[\w./ -]{3,40}", p["mpn"]):
        ld["mpn"] = ld["sku"] = p["mpn"]
    if p["colors"]:
        ld["color"] = X.COLOR_NAME[p["colors"][0]]
    if p["mats"]:
        ld["material"] = X.MATERIAL_NAME[p["mats"][0]]
    if p["dims"].get("w"):
        ld["additionalProperty"] = [{"@type": "PropertyValue", "name": "Průměr pouzdra", "value": p["dims"]["w"], "unitCode": "MMT"}]
    ld = {k2: v for k2, v in ld.items() if v}

    sizes_html = f'<p class="dimline">{R.RULER_ICON}<span>{E(sl)}</span></p>' if sl else ""
    body = (f'<div class="prod">{gal}<div class="prod__info"><h1>{E(p["name"])}</h1><div class="meta">{"".join(meta)}</div>{sizes_html}{bestbox}{fit}{offers_html}</div></div>'
            f'<div class="prod__more"><div>{dimfig}{spec_html}</div><div>{desc_html}{hist_html}</div></div>{sim_html}')
    cr = crumbs_for(k) + [(R.shorten(p["name"], 60), f"/produkt/{p['slug']}/")]
    return S.layout(f"/produkt/{p['slug']}/", title, desc, body, crumbs=cr, jsonld=[ld], preload_img=(imgs[0], main_ss, R.MAIN_SIZES) if imgs else None, og_type="product",
                    og_img=orig_imgs[0] if orig_imgs else None, noindex=not p["index"])


def gone_page(S, g):
    k = g["cat"] if g["cat"] in X.TREE else "panske-hodinky"
    sim = sorted([q for q in S.ctx["by_cat"].get(k, []) if q["page"]], key=lambda q: abs(q["price"] - g["price"]))[:8]
    body = (f'<div class="prod"><div class="gal"><div class="gal__main"><img src="{E(R.img_url(g["img"], "main") or "/img/ui/placeholder.svg")}" alt="{E(g["name"])}" width="640" height="640"></div></div>'
            f'<div class="prod__info"><h1>{E(g["name"])}</h1><div class="gone"><b>Momentálně nedostupné.</b> Žádný ze sledovaných obchodů teď tenhle kus nemá v nabídce. '
            f'Naposledy stál {R.kc(g["price"])}. Podívejte se na podobné níže, nebo se vraťte později.</div>'
            f'<p><a class="btn" href="/{k}/">{E(cat_name(k))}</a></p></div></div>'
            f'<section class="sec"><h2>Podobné kusy skladem</h2>{S.grid(sim)}</section>')
    return S.layout(f"/produkt/{g['slug']}/", f"{g['name']} – momentálně nedostupné" + SUFFIX, f"{g['name']} teď není v nabídce. Podobné kusy a jejich ceny.",
                    body, crumbs=crumbs_for(k) + [(R.shorten(g["name"], 60), f"/produkt/{g['slug']}/")], noindex=True)


def listing_body(S, path, h1, lead, items, jsn, icon, texts_key=None, extra_ld=None, links=None, links_label="Upřesnit", extra="", brand_pages=None):
    t = TX.get(texts_key) if texts_key else None
    intro = t["intro"] if t and t.get("intro") else ""
    if intro and fresh() in lead:       # hand-written intros replace the lead; keep the "prices checked" date
        intro = f"{intro.rstrip()} {fresh()}"
    kids = [k for k in getattr(S, "kids", {}).get(path, []) if k[0] != path]
    cats = list(links or [])
    if kids:
        seen = {u for u, _, _ in cats}
        cats += [k for k in sorted(kids, key=lambda k: -k[2])[:40] if k[0] not in seen]
    gl = S.guide_links.get(path, [])
    if gl:
        extra += '<p class="muted guidel">Z poradny: ' + " · ".join(f'<a class="lnk" href="{u}">{E(t_)}</a>' for u, t_, _ in gl[:3]) + "</p>"
    band = S.band(h1, intro or lead, icon, extra)
    prose, qa = TX.generated(texts_key, items, h1, S)
    if t and t.get("body"):
        prose = t["body"] + TX.extra_for(items, h1)
    if t and t.get("faq"):
        qa = t["faq"]
    faq_html, faq_ld = S.faq(qa)
    fc = facets(items, cats, links_label)
    if brand_pages:
        fc["brandpages"] = brand_pages
    rest = [k for k in sorted(kids, key=lambda k: -k[2])[40:260] if k[0] not in {u for u, _, _ in cats}]
    body = band + f'<div class="wrap">{S.listing(items, jsn, facets=fc)}' + \
        (f'<div class="prose">{prose}</div><!--/prose-->' if prose else "") + faq_html + \
        (f'<details class="morelinks"><summary>Další výběry ({len(rest)})</summary>{S.chips([(u, t, n) for u, t, n in rest])}</details>' if rest else "") + "</div>"
    return body, [faq_ld] + (extra_ld or [])


def room_page(S, room, items, subs, jsn):
    name, h1, blurb = X.ROOMS[room][0], X.ROOMS[room][1], X.ROOMS[room][2]
    lo, med, hi = price_stats(items)
    n = len(items)
    title = f"{h1} – srovnání cen z {S.stats['shops']} obchodů" + SUFFIX
    desc = f"{h1}: {blurb.lower()}. {about(n)} kusů z českých e‑shopů na jednom místě ✓ ceny od {R.kc(lo)} ✓ ceny ověřujeme každou noc."
    tiles = S.tiles([(k, cat_name(k), len(ps)) for k, ps in sorted(subs, key=lambda x: -len(x[1]))])
    lead = f"{blurb}. {n} {R.plural(n, 'kus', 'kusy', 'kusů')} z {len({o['shop'] for p in items for o in p['offers']})} obchodů, ceny od {R.kc(lo)}. {fresh()}"
    body, lds = listing_body(S, f"/{room}/", E(h1), lead, items, jsn, X.ICON[room], texts_key=f"room:{room}", extra=tiles)
    return S.layout(f"/{room}/", title, desc, body, crumbs=[HOME, (name, f"/{room}/")], jsonld=lds, full=True)


def about(n):
    """A count that does not change the title every night: 3 417 -> "3 400+", 87 -> "80+", 12 -> "12"."""
    if n < 20:
        return str(n)
    step = 100 if n >= 1000 else 10
    return f"{n // step * step:,}".replace(",", "\u00a0") + "+"


def category_title(h1, n, lo):
    """'Pánské hodinky – 3 400+ kusů od 932 Kč | Vteřinka' (16. 11. 2026: the phrase first, then what the page offers;
    a count and a price make the result stand out next to 'Komody | FAVI.cz'). Falls back to a shorter form past ~65 chars."""
    t = f"{h1} – {about(n)} {R.plural(n, 'kus', 'kusy', 'kusů')} od {R.kc(lo)}"
    if len(t + SUFFIX) > 66:
        t = f"{h1} – ceny od {R.kc(lo)}"
    return t + SUFFIX


def category_desc(h1, n, shops, lo, k=None):
    what = "velikosti pouzdra, strojku a řemínku" if k in X.WATCH_CATS else "kovu, kamene a ceny" if k in X.JEWEL_CATS else "materiálu a ceny"
    return (f"{h1} z {shops} {R.plural(shops, 'českého e‑shopu', 'českých e‑shopů', 'českých e‑shopů')} na jednom místě ✓ ceny od {R.kc(lo)} "
            f"✓ filtr podle {what} ✓ ceny ověřujeme každou noc.")


def listing_desc(h1, items, S, lo):
    """Meta description from the page's own data (count, entry price, shops, most common brands, the comparison promise), <= ~158 chars: every page differs."""
    n = len(items)
    shops = len({o["shop"] for p in items for o in p["offers"]})
    brands = [b for b, _ in Counter(p["brand"] for p in items if p["brand"]).most_common(3)]
    d = f"{h1}: {n} {R.plural(n, 'kus', 'kusy', 'kusů')} od {R.kc(lo)} z {shops} {R.plural(shops, 'obchodu', 'obchodů', 'obchodů')}"
    if len(brands) >= 2 and not any(b.lower() in h1.lower() for b in brands):
        d += ". Nejčastěji " + ", ".join(brands)
    d += ". Cena stejného modelu v obchodech vedle sebe ✓ ověřeno dnes"
    return d if len(d) <= 160 else d[:157].rsplit(" ", 1)[0] + "…"


def fresh():
    return f"Ceny jsme naposledy ověřili {TODAY.day}. {TODAY.month}."


WATCH_TYPES = [("digitalni", "Digitální", "digitalni-hodinky"), ("sportovni", "Sportovní", "sportovni-hodinky"), ("klasicke", "Klasické", "klasicke-hodinky")]


def category_page(S, k, items, jsn):
    parent = SC.SUB_PARENT.get(k)
    name, room, h1 = (SC.SUBCATS[k][0], X.CATS[parent][1], SC.SUBCATS[k][2]) if parent else (X.CATS[k][0], X.CATS[k][1], X.CATS[k][2])
    lo, med, hi = price_stats(items)
    n = len(items)
    shops = len({o['shop'] for p in items for o in p['offers']})
    title = category_title(h1, n, lo)
    desc = category_desc(h1, n, shops, lo, k)
    if parent:      # a subcategory: the other subcategories of its category
        sibs = [(c, cat_name(c), len(S.ctx["by_cat"][c])) for c in S.subs_of[parent] if c != k]
    elif S.subs_of.get(k):      # a category with subcategories: those first (Favi-style), like a shop's category tree
        sibs = [(c, cat_name(c), len(S.ctx["by_cat"][c])) for c in S.subs_of[k]]
    else:
        sibs = [(c, cat_name(c), len(S.ctx["by_cat"][c])) for c in X.CATS if X.CATS[c][1] == room and c != k and c in S.cat_ok]
    lead = f"{n} {R.plural(n, 'kus', 'kusy', 'kusů')} skladem, ceny od {R.kc(lo)} do {R.kc(hi)}. Polovina stojí méně než {R.kc(med)}. {fresh()}"
    types = ""
    if k in X.WATCH_CATS:      # watches by type first (digital / classic / sport: what people pick after "who wears it"), then the other wearers
        tt = [(f"{k}/{slug}", f"{label}| {name[:1].lower() + name[1:]}", S.landings[f"/{k}/{slug}/"]["n"], icon)
              for slug, label, icon in WATCH_TYPES if f"/{k}/{slug}/" in S.landings]
        types = (f'<p class="tilelab">{E(name)} podle typu</p>' + S.tiles(tt)) if tt else ""
    bp = {b: f"/{k}/{X.slugify(b)}/" for b in {p["brand"] for p in S.ctx["by_cat"][k] if p["brand"]}
          if f"/{k}/{X.slugify(b)}/" in S.landings} if k in LD.BRAND_PAGE_CATS else {}      # filter "Značka" -> its own page (Kenny 20. 11.)
    body, lds = listing_body(S, f"/{k}/", E(h1), lead, items, jsn, X.ICON[k], texts_key=f"cat:{k}", links=[], links_label="Upřesnit", brand_pages=bp,
                             extra=types + ((f'<p class="tilelab">Další hodinky</p>' + S.chips([(f"/{c}/", nm, n) for c, nm, n in sibs])) if types and sibs else S.tiles(sibs)))
    return S.layout(f"/{k}/", title, desc, body, crumbs=crumbs_for(k), jsonld=lds, full=True)


def landing_page(S, L, items, jsn):
    h1, path = L["h1"], L["path"]
    lo, med, hi = price_stats(items)
    n = len(items)
    shops = len({o["shop"] for p in items for o in p["offers"]})
    title = (L["title"] + (SUFFIX if "Vteřinka" not in L["title"] else "")) if L.get("title") else category_title(h1, n, lo)       # same pattern as the categories: phrase, count, entry price
    desc = L.get("desc") or listing_desc(h1, items, S, lo)
    lead = L.get("lead") or f"{n} {R.plural(n, 'kus', 'kusy', 'kusů')} z {shops} {R.plural(shops, 'obchodu', 'obchodů', 'obchodů')}, ceny od {R.kc(lo)} do {R.kc(hi)}."
    par = L["parent"]
    sibs = [x for x in S.kids.get(par, []) if x[0] != path] if par else []
    chips = sorted(sibs, key=lambda x: -x[2])[:40]
    icon = X.ICON.get(L.get("cat") or "", "hodinky")
    body, lds = listing_body(S, path, E(h1), lead, items, jsn, icon, texts_key="landing:" + L["slug"], links=chips, links_label="Podobné výběry")
    cr = [HOME]
    if L.get("cat"):
        room = X.TREE[L["cat"]][1]
        if room:
            cr.append((cat_name(room), f"/{room}/"))
        cr.append((cat_name(L["cat"]), f"/{L['cat']}/"))
        if par and par != f"/{L['cat']}/" and par in S.landings:
            cr.append((S.landings[par]["h1"], par))
    cr.append((h1, path))
    return S.layout(path, title, desc, body, crumbs=cr, jsonld=lds, full=True)


def brand_page(S, b, items, jsn):
    name = S.ctx["brand_name"][b]
    lo, med, hi = price_stats(items)
    cats = Counter(p["cat"] for p in items).most_common(8)
    watch = sum(1 for p in items if p["cat"] in X.WATCH_CATS) >= len(items) / 2
    bh1 = f"Hodinky {name}" if watch else f"{name} šperky"
    title = category_title(bh1, len(items), lo)
    desc = listing_desc(bh1, items, S, lo)
    lead = f"{len(items)} {R.plural(len(items), 'kus', 'kusy', 'kusů')} značky {E(name)}, nejčastěji " + ", ".join(cat_name(c).lower() for c, _ in cats[:3]) + "."
    links = [(f"/{c}/", cat_name(c), n) for c, n in cats]
    body, lds = listing_body(S, f"/znacky/{b}/", E(name), lead, items, jsn, None, texts_key=f"brand:{b}", links=links, links_label="Kategorie")
    return S.layout(f"/znacky/{b}/", title, desc, body, crumbs=[HOME, ("Značky", "/znacky/"), (name, f"/znacky/{b}/")], jsonld=lds, full=True)


def sale_page(S, items, jsn):
    lo, med, hi = price_stats(items)
    cats = Counter(p["cat"] for p in items).most_common(16)
    links = [(f"/{c}/", cat_name(c), n) for c, n in cats]
    lead = f"{len(items)} {R.plural(len(items), 'kus', 'kusy', 'kusů')}, které mají v obchodě teď nižší cenu než původní. Řazeno od největší slevy."
    body, lds = listing_body(S, "/slevy/", "Hodinky a šperky ve slevě", lead, items, jsn, "hodinky", texts_key="slevy", links=links, links_label="Kategorie")
    body = body.replace('data-order="pop"', 'data-order="sale"').replace('<option value="sale">', '<option value="sale" selected>')
    return S.layout("/slevy/", "Hodinky a šperky ve slevě – akce e‑shopů" + SUFFIX, f"Hodinky a šperky ve slevě: {len(items)} kusů z českých e‑shopů. Seřazeno od největší slevy, ceny denně aktualizované.",
                    body, crumbs=[HOME, ("Slevy", "/slevy/")], jsonld=lds, full=True)


BLOG_PER_PAGE = 12
BLOG_PHOTOS = json.loads((APP / "content/guides/photos.json").read_text()) if (APP / "content/guides/photos.json").exists() else {}


def blog_photo(g, size):
    ph = BLOG_PHOTOS.get(g["slug"])
    return (ph, f"/img/blog/{g['slug']}-{size}.jpg") if ph and (APP / f"static/img/blog/{g['slug']}-{size}.jpg").exists() else (None, None)


def reading_min(g):
    words = len(re.sub(r"<[^>]+>", " ", g["intro"] + " " + g["body"]).split())
    return max(2, round(words / 190))


def guide_page(S, g, picks):
    path = f"/poradna/{g['slug']}/"
    title = (g.get("title") or g["h1"]) + SUFFIX
    desc = g.get("description") or (re.sub(r"<[^>]+>", "", g["intro"]) or g["h1"])[:155]
    faq_html, faq_ld = S.faq(g.get("faq", []))
    rel = [(u, S.landings[u]["h1"]) for u in g.get("related", []) if u in S.landings]
    rel += [(u, cat_name(u.strip("/"))) for u in g.get("related", []) if u.strip("/") in X.TREE]
    rel_html = ("<h2>Související stránky</h2>" + S.chips([(u, t, 0) for u, t in rel[:8]])) if rel else ""
    picks_html = f'<section class="sec"><div class="sec__h"><h2>Výběr z nabídky</h2></div>{S.grid(picks)}</section>' if len(picks) >= 4 else ""
    ph, img = blog_photo(g, "1200")
    fig = ""
    if ph:
        fig = (f'<figure class="post__img"><img src="{img}" srcset="{blog_photo(g, "640")[1]} 640w, {img} 1200w" sizes="(max-width:800px) 92vw, 760px" width="1200" height="750" alt="{E(ph["alt"])}" fetchpriority="high">'
               f'<figcaption>Foto: <a href="{E(ph["page"])}" rel="noopener" target="_blank">{E(ph["by"])} / Pexels</a></figcaption></figure>')
    body = (f'<article class="post"><header class="post__h"><p class="post__meta"><a href="/poradna/">Poradna</a> · {reading_min(g)} min čtení</p><h1>{E(g["h1"])}</h1>'
            f'<p class="lead">{g["intro"]}</p></header>{fig}<div class="prose">{g["body"]}</div>'
            f'{picks_html}<div class="post__rel">{rel_html}</div>{faq_html}</article>')
    art = {"@context": "https://schema.org", "@type": "Article", "headline": g["h1"], "description": desc, "mainEntityOfPage": S.url(path),
           "datePublished": g.get("date", TODAY.isoformat()), "dateModified": TODAY.isoformat(),
           "author": {"@type": "Organization", "name": "Vteřinka", "url": BASE + "/"}, "publisher": {"@type": "Organization", "name": "Vteřinka", "url": BASE + "/", "logo": {"@type": "ImageObject", "url": BASE + "/favicon-512.png"}}}
    if ph:
        art["image"] = [S.url(img)]
    return S.layout(path, title, desc, body, crumbs=[HOME, ("Poradna", "/poradna/"), (g["h1"], path)], jsonld=[art, faq_ld], preload_img=img if ph else None, og_img=S.url(img) if ph else None)


def guides_index(S, guides):
    path, cur, pages = S.pg or ("/poradna/", 1, 1)
    chunk = list(guides.items())[(cur - 1) * BLOG_PER_PAGE:cur * BLOG_PER_PAGE]
    cards = []
    for i, (p, g) in enumerate(chunk):
        ph, img = blog_photo(g, "640")
        pic = f'<img src="{img}" width="640" height="400" alt="{E(ph["alt"])}"{"" if i < 3 else " loading=lazy"}>' if ph else ""
        ex = re.sub(r"<[^>]+>", "", g["intro"])
        ex = ex if len(ex) <= 140 else ex[:140].rsplit(" ", 1)[0] + "…"
        cards.append(f'<li class="bc"><a class="bc__img" href="{p}" tabindex="-1" aria-hidden="true">{pic}</a><div class="bc__b"><p class="post__meta">{reading_min(g)} min čtení</p>'
                     f'<h2><a href="{p}">{E(g["h1"])}</a></h2><p>{E(ex)}</p></div></li>')
    body = ('<div class="blogh"><h1>Poradna</h1><p class="lead">Jak vybrat velikost hodinek podle zápěstí, co znamená 10 ATM, čím se liší automat od quartzu a jak se starat o stříbro. Praktické rady bez reklamních řečí.</p></div>'
            f'<ul class="blog">{"".join(cards)}</ul>{R.pager_html(path, cur, pages)}')
    return S.layout("/poradna/", "Poradna – jak vybrat hodinky a šperky" + SUFFIX, "Rady k výběru hodinek a šperků: velikost pouzdra podle zápěstí, vodotěsnost, strojky, kovy, velikost prstenu a péče o šperky.", body,
                    crumbs=[HOME, ("Poradna", "/poradna/")])


def brands_index(S, pages, names):
    groups = defaultdict(list)
    for b, ps in sorted(pages.items(), key=lambda x: names[x[0]].lower()):
        ch = X.slugify(names[b])[:1].upper() or "#"
        groups[ch if ch.isalpha() else "#"].append((b, ps))
    top = sorted(pages.items(), key=lambda x: -len(x[1]))[:24]
    body = '<h1>Značky hodinek a šperků</h1><p class="lead">Značky, které teď mají zboží ve sledovaných obchodech.</p>' + \
        S.chips([(f"/znacky/{b}/", names[b], len(ps)) for b, ps in top]) + "".join(
            f'<p class="letter">{ch}</p><div class="cols3">' + "".join(f'<a href="/znacky/{b}/">{E(names[b])} <small>{len(ps)}</small></a>' for b, ps in lst) + "</div>"
            for ch, lst in sorted(groups.items()))
    return S.layout("/znacky/", "Značky hodinek a šperků A–Z" + SUFFIX, f"{len(pages)} značek hodinek a šperků se srovnáním cen: Prim, Casio, Seiko, Citizen, Tissot, Pandora, Swarovski a další.",
                    body, crumbs=[HOME, ("Značky", "/znacky/")])


def categories_index(S, by_room, by_cat):
    parts = []
    for room in X.TOP:
        if room not in S.nav_ok:
            continue
        subs = [(k, cat_name(k), len(by_cat[k])) for k in X.CATS if X.CATS[k][1] == room and k in S.cat_ok]
        parts.append(f'<section class="catgrp"><h2><a href="/{room}/"><img src="/img/ic/{X.ICON[room]}.webp" alt="" width="56" height="56" loading="lazy">{E(X.ROOMS[room][0])}</a></h2>{S.tiles(subs)}</section>')
    hubs = sorted([L for L in S.landings.values() if L["parent"] is None], key=lambda L: -L["n"])
    extra = ('<h2 style="margin-top:34px">Oblíbené výběry</h2>' + S.chips([(L["path"], L["h1"], L["n"]) for L in hubs])) if hubs else ""
    n_cats = len(S.cat_ok)
    body = f'<h1>Všechny kategorie</h1><p class="lead">{n_cats} kategorií hodinek, šperků a doplňků.</p><div class="catgrid">{"".join(parts)}</div>{extra}'
    return S.layout("/kategorie/", "Kategorie hodinek a šperků" + SUFFIX, f"Přehled {n_cats} kategorií: pánské, dámské a dětské hodinky, prsteny, náušnice, náhrdelníky, náramky, přívěsky a řemínky.",
                    body, crumbs=[HOME, ("Kategorie", "/kategorie/")])


def shop_page(S, s, items, jsn):
    """One shop: what it sells here (its categories), its products sorted like everywhere else, and where it is the
    cheapest of several shops."""
    sid, name = s["id"], s["name"]
    lo, med, hi = price_stats(items)
    n = len(items)
    cats = Counter(p["cat"] for p in items)
    tiles = S.tiles([(k, cat_name(k), c) for k, c in cats.most_common(14) if k in S.cat_ok])
    multi = [p for p in items if len(p["offers"]) > 1]
    best = sum(1 for p in multi if p["offers"][0]["shop"] == sid)
    cmp_txt = (f" {len(multi)} {R.plural(len(multi), 'kus nabízí', 'kusy nabízejí', 'kusů nabízí')} i jiné obchody, u {best} z nich je {E(name)} nejlevnější."
               if multi else "")
    lead = (f"{n} {R.plural(n, 'kus', 'kusy', 'kusů')} z e‑shopu {E(s['domain'])} v {len(cats)} {R.plural(len(cats), 'kategorii', 'kategoriích', 'kategoriích')}, "
            f"ceny od {R.kc(lo)}.{cmp_txt}")
    # shop searches are "<shop> hodinky" / "<shop> šperky": the shop's main department names the page
    watches = sum(1 for p in items if p["cat"] in X.WATCH_CATS)
    word = "hodinky" if watches >= len(items) / 2 else "šperky" if watches < len(items) / 5 else "hodinky a šperky"
    h1 = f"{name} {word}"
    title = f"{h1} – nabídka a srovnání cen" + SUFFIX
    desc = f"{name}: {n} {R.plural(n, 'kus', 'kusy', 'kusů')} hodinek a šperků, ceny od {R.kc(lo)}. Porovnejte s dalšími českými e‑shopy na jednom místě."
    head = f'<div class="shophead" style="--c:{s.get("color", "#888")}">{R.shop_logo(S.shop(sid), big=True)}</div>' if s.get("logo") else ""
    body, lds = listing_body(S, f"/obchody/{sid}/", E(h1), lead, items, jsn, None, texts_key=f"shop:{sid}", extra=head + tiles)
    return S.layout(f"/obchody/{sid}/", title, desc, body, crumbs=[HOME, ("Obchody", "/obchody/"), (name, f"/obchody/{sid}/")], jsonld=lds, full=True)


def shops_page(S, shops, present, products):
    cnt = Counter(o["shop"] for p in products for o in p["offers"])
    dept = {}
    for p in products:
        for o in p["offers"]:
            dept.setdefault(o["shop"], Counter())[X.TREE[p["cat"]][1]] += 1
    def li(s):
        top = ", ".join(X.ROOMS[r][0].lower() for r, _ in dept.get(s["id"], Counter()).most_common(3))
        return (f'<li style="--c:{s.get("color", "#888")}" data-name="{E(X.fold(s["name"]))}">{R.shop_logo(S.shop(s["id"]), big=True)}'
                f'<h3><a href="/obchody/{s["id"]}/">{E(s["name"])}</a></h3><p class="muted">{cnt.get(s["id"], 0)} kusů · {E(top)}</p></li>')
    lis = "".join(li(s) for s in sorted(shops, key=lambda s: X.fold(s["name"])) if s["id"] in present)
    body = (f'<h1>Obchody, které srovnáváme</h1><p class="lead">{len(present)} českých e‑shopů s hodinkami a šperky. Ceny a dostupnost bereme z jejich produktových feedů. Ceny obnovujeme každý den, nabídku produktů jednou týdně.</p>'
            '<p><label class="sr" for="shopq">Najít obchod</label><input id="shopq" class="shopq" type="search" placeholder="Najít obchod…" autocomplete="off"></p>'
            f'<ul class="shoplist" id="shoplist">{lis}</ul><p class="muted" style="margin-top:18px;font-size:.88rem">Loga a názvy obchodů patří jejich majitelům a uvádíme je jen k označení obchodu, jehož nabídku porovnáváme. Nejde o oficiální doporučení ani partnerství. Odstranění loga na žádost: <a class="lnk" href="/kontakt/">kontakt</a>.</p>')
    return S.layout("/obchody/", "Obchody s hodinkami a šperky, které srovnáváme" + SUFFIX, "Seznam českých e‑shopů s hodinkami a šperky, jejichž ceny Vteřinka srovnává.", body,
                    crumbs=[HOME, ("Obchody", "/obchody/")])


def about_page(S, present):
    body = (f'<div class="prose" style="margin-top:0"><h1>Jak srovnáváme</h1>'
            f'<p>Vteřinka je srovnávač cen hodinek a šperků. Nic neprodáváme a nesbíráme objednávky. Každý den obnovíme ceny a jednou týdně nabídku z {len(present)} českých e‑shopů, roztřídíme ji podle toho, pro koho hodinky jsou a jaký je to šperk, a stejné kusy z různých obchodů dáme k sobě.</p>'
            '<h2>Jak poznáme, že jde o stejné hodinky</h2><p>Mezi obchody párujeme podle čárového kódu (EAN) a podle značky s referenčním číslem výrobce, třeba Casio MTP‑1302PD‑1A nebo Tissot T137.407.11.041.00. Stejný model se liší jen barvou ciferníku nebo řemínkem? Pak má každá varianta vlastní stránku, protože jde o jiné referenční číslo. U šperků spojíme velikosti jednoho prstenu na jednu stránku a ke každé velikosti ukážeme cenu. Když si nejsme jistí, necháme kusy zvlášť.</p>'
            '<h2>Parametry</h2><p>Průměr pouzdra, sklíčko, vodotěsnost, strojek a materiál přebíráme z názvu a popisu, které obchod uvádí. Když obchod údaj nenapíše, nehádáme ho. Před nákupem si důležitý parametr vždy ověřte v e‑shopu, hlavně vodotěsnost, pokud chcete s hodinkami plavat.</p>'
            '<h2>Chytré hodinky tu nejsou</h2><p>Srovnáváme klasické hodinky: automatické, mechanické, quartz, solární a řízené rádiem. Chytré hodinky a fitness náramky jsou elektronika s jinými parametry, proto je záměrně vynecháváme.</p>'
            '<h2>Odkud jsou ceny</h2><p>Ceny, dostupnost, obrázky a popisy posílají obchody v produktových feedech. Cena se v obchodě může mezi naší aktualizací a vaším nákupem změnit; platí vždy cena v e‑shopu. Vývoj ceny a „nejnižší cenu za 30 dní“ počítáme jen z hodnot, které jsme sami zaznamenali.</p>'
            '<h2>Jak web vydělává</h2><p>Když přes náš odkaz nakoupíte, obchod nám může zaplatit provizi z partnerského programu (síť CJ). Cenu pro vás to nemění a pořadí nabídek neovlivňuje: řadíme vždy od nejlevnější.</p>'
            f'<h2>Kontakt</h2><p>Chybu v ceně, parametru nebo zařazení nám napište na <a class="lnk" href="mailto:{R.OPERATOR["email"]}">{R.OPERATOR["email"]}</a>. Provozovatel a další údaje jsou na stránce <a class="lnk" href="/kontakt/">Kontakt</a>.</p></div>')
    return S.layout("/jak-srovnavame/", "Jak srovnáváme ceny hodinek a šperků" + SUFFIX, "Jak Vteřinka získává ceny hodinek a šperků, páruje stejné modely mezi obchody podle referenčního čísla a z čeho žije.", body,
                    crumbs=[HOME, ("Jak srovnáváme", "/jak-srovnavame/")])


def contact_page(S):
    o = R.OPERATOR
    body = (f'<div class="prose" style="margin-top:0"><h1>Kontakt</h1><p>Vteřinka je srovnávač cen hodinek a šperků. Nic neprodáváme, objednávky vyřizují e‑shopy, na které odkazujeme. '
            f'S dotazem k objednávce, reklamaci nebo dopravě se proto obracejte přímo na obchod.</p>'
            f'<h2>Provozovatel webu</h2><table class="spec"><tr><th>Jméno</th><td>{o["name"]}</td></tr><tr><th>Sídlo</th><td>{o["address"]}</td></tr>'
            f'<tr><th>IČO</th><td>{o["ico"]}</td></tr><tr><th>DPH</th><td>{o["vat"][0].upper() + o["vat"][1:]}</td></tr>'
            f'<tr><th>Datová schránka</th><td>{o["ds"]}</td></tr><tr><th>E‑mail</th><td><a class="lnk" href="mailto:{o["email"]}">{o["email"]}</a></td></tr></table>'
            '<h2>Co nám napsat</h2><p>Chybná cena, parametr nebo zařazení, nefunkční odkaz, nebo obchod, který bychom měli srovnávat. U chyby prosím pošlete odkaz na stránku.</p></div>')
    return S.layout("/kontakt/", "Kontakt a provozovatel" + SUFFIX, "Kontakt na provozovatele srovnávače cen hodinek a šperků Vteřinka.", body, crumbs=[HOME, ("Kontakt", "/kontakt/")])


def privacy_page(S):
    o = R.OPERATOR
    body = ('<div class="prose" style="margin-top:0"><h1>Ochrana osobních údajů a cookies</h1>'
            f'<h2>Správce údajů</h2><p>{o["name"]}, {o["address"]}, IČO {o["ico"]}, {o["vat"]}. Kontakt: <a class="lnk" href="mailto:{o["email"]}">{o["email"]}</a>. Dozorovým úřadem je Úřad pro ochranu osobních údajů (uoou.cz), u kterého můžete podat stížnost.</p>'
            '<p>Vteřinka nemá registraci, účty ani formuláře. Neukládáme o vás žádné osobní údaje.</p>'
            '<h2>Měření návštěvnosti</h2><p>Google Analytics 4 (Google Ireland Ltd.) je na stránce ve výchozím režimu „bez souhlasu“ (Google Consent Mode): dokud nedáte souhlas v liště, nenastavuje cookies, neukládá identifikátory a o návštěvě se do Googlu posílá jen anonymní signál bez cookies. Po souhlasu měříme, které stránky lidé čtou a na které obchody klikají. Souhlas můžete kdykoli změnit odkazem „Nastavení cookies“ v patičce.</p>'
            '<h2>Odkazy do obchodů</h2><p>Odkazy do e‑shopů vedou přes partnerskou síť (CJ), která si může uložit cookie, aby obchod poznal, že jste přišli od nás. Řídí se zásadami té sítě a obchodu.</p>'
            '<h2>Nástroj „Sedí mi na zápěstí?“</h2><p>Obvod zápěstí, který zadáte u hodinek nebo ve filtru, se počítá jen ve vašem prohlížeči a nikam se neodesílá. Prohlížeč si ho zapamatuje, abyste ho nemuseli zadávat znovu.</p></div>')
    return S.layout("/ochrana-osobnich-udaju/", "Ochrana osobních údajů" + SUFFIX, "Jak Vteřinka zachází s osobními údaji a cookies.", body,
                    crumbs=[HOME, ("Ochrana osobních údajů", "/ochrana-osobnich-udaju/")])


def search_page(S):
    body = '<h1>Hledání</h1><p class="lead" id="sq">Napište, co hledáte, do pole nahoře.</p><ul class="grid" id="sres"></ul>'
    return S.layout("/hledat/", "Hledání" + SUFFIX, "Hledání v hodinkách a špercích na Vteřince", body, noindex=True)


# the most searched categories, in order of demand (pánské hodinky, dámské hodinky, prsteny, náušnice, náramky…)
HOME_CATS = ["panske-hodinky", "damske-hodinky", "detske-hodinky", "digitalni-hodinky", "klasicke-hodinky", "sportovni-hodinky", "kapesni-hodinky",
             "prsteny", "nausnice", "nahrdelniky", "naramky", "snubni-prsteny", "privesky", "retizky"]       # row 1 watches, row 2 jewellery (7 tiles per row); the three types are hub pages
SHOWCASE_MIN_PRICE = 900


def home_page(S, products, by_room, by_cat, sale):
    st = S.stats

    def showcase(pool, n=10, per_cat=3, cats=None):
        """Home rows: real watches and jewellery with a photo, not straps or boxes; at most three of one category."""
        out, seen = [], Counter()
        for p in pool:
            if (p["img"] and p["price"] >= SHOWCASE_MIN_PRICE and p["cat"] in (cats or (X.WATCH_CATS | X.JEWEL_CATS)) and seen[p["cat"]] < per_cat):
                out.append(p)
                seen[p["cat"]] += 1
                if len(out) == n:
                    break
        return out
    # watches are the main business: 10 multi-shop watches (two full rows), filled up from the best single-shop ones; jewellery only one row of 5
    multi = [p for p in products if len(p["offers"]) > 1]
    hot = showcase(multi, n=10, per_cat=5, cats=X.WATCH_CATS)
    if len(hot) < 10:
        hot += [p for p in showcase(products, n=10, per_cat=5, cats=X.WATCH_CATS) if p not in hot][:10 - len(hot)]
    jewels = showcase(multi, n=5, per_cat=2, cats=X.JEWEL_CATS) or showcase(products, n=5, per_cat=2, cats=X.JEWEL_CATS)
    sale = showcase(sale, n=5, per_cat=3, cats=X.WATCH_CATS) or showcase(sale, n=5)
    tiles = S.tiles([(k, R.NAV_HUBS[k][0], S.landings[f"/{k}/"]["n"], R.NAV_HUBS[k][1]) if k in R.NAV_HUBS else (k, cat_name(k), len(by_cat[k]))
                                   for k in HOME_CATS if (k in R.NAV_HUBS and f"/{k}/" in S.landings) or (k not in R.NAV_HUBS and k in S.cat_ok)], "cattiles", 96)
    hubs = [L for L in S.landings.values() if L["parent"] is None and L["index"]]
    wh = [L for L in hubs if "hodinky" in L["slug"]]
    jh = [L for L in hubs if "sperky" in L["slug"]]
    # most searched brands first (Google Ads CZ 11/2026: casio 9 900, g-shock 5 400, tissot 5 400, pandora 14 800 with "náramek", seiko 4 400, prim 3 600, swarovski, citizen/festina 2 900)
    bch = []
    for label, path in (("Casio", "/znacky/casio/"), ("G-Shock", "/g-shock-hodinky/"), ("Tissot", "/znacky/tissot/"), ("Seiko", "/znacky/seiko/"), ("Prim", "/znacky/prim/"), ("Citizen", "/znacky/citizen/"),
                        ("Festina", "/znacky/festina/"), ("Orient", "/znacky/orient/"), ("Timex", "/znacky/timex/"), ("Fossil", "/znacky/fossil/"), ("Daniel Wellington", "/znacky/daniel-wellington/"),
                        ("Michael Kors", "/znacky/michael-kors/"), ("Pandora", "/znacky/pandora/"), ("Swarovski", "/znacky/swarovski/"), ("Tous", "/znacky/tous/"), ("Guess", "/znacky/guess/")):
        b = path.split("/")[-2]
        n_b = len(S.ctx["brands"].get(b, [])) if path.startswith("/znacky/") else (S.landings[path]["n"] if path in S.landings else 0)
        if n_b >= 10:
            bch.append((path, label, n_b))
    brand_chips = S.chips(bch) if len(bch) >= 6 else ""
    picks = S.chips([(L["path"], L["h1"], L["n"]) for L in sorted(wh, key=lambda L: -L["n"])[:10]])
    jpicks = S.chips([(L["path"], L["h1"], L["n"]) for L in sorted(jh, key=lambda L: -L["n"])[:10]])
    guides_sec = (f'<section class="sec"><div class="sec__h"><h2>Z poradny</h2><a href="/poradna/">Všechny články →</a></div>' + S.chips([(p, g["h1"], 0) for p, g in list(S.guides.items())[:8]]) + "</section>") if S.guides else ""
    cnt = Counter(o["shop"] for p in products for o in p["offers"])
    top_shops = [sid for sid, _ in cnt.most_common() if S.shop(sid).get("logo")][:14]
    shop_strip = (f'<section class="sec"><div class="sec__h"><h2>Obchody, které srovnáváme</h2><a href="/obchody/">Všech {len(cnt)} obchodů →</a></div><ul class="shoptiles">'
                  + "".join(f'<li><a href="/obchody/{sid}/" title="{E(S.shop(sid)["name"])}">{R.shop_logo(S.shop(sid))}</a></li>' for sid in top_shops)
                  + "</ul></section>") if len(top_shops) >= 4 else ""
    row = lambda ps: '<ul class="grid grid--5">' + "".join(S.card(p) for p in ps) + "</ul>"
    n_txt = f"{st['products']:,}".replace(",", " ")
    n_w = sum(len(by_cat.get(k, [])) for k in X.WATCH_CATS)
    hero_btns = "".join(f'<a class="btn btn--lg {cls}" href="/{k}/">{t}</a>' for k, t, cls in (("panske-hodinky", "Pánské hodinky", "btn--cta"), ("damske-hodinky", "Dámské hodinky", "btn--g"))
                        if k in S.cat_ok)
    body = f"""<section class="hero"><div class="wrap"><div class="hero__t"><p class="eyebrow">Srovnávač hodinek a šperků</p><h1>Hodinky, které <em>sednou</em>. Za nejnižší cenu.</h1>
<p class="lead">{f"{n_w:,}".replace(",", " ")} hodinek a k nim šperky z {st['shops']} českých e‑shopů na jednom místě. Stejný model podle referenčního čísla vedle sebe, od nejlevnějšího. Vyberte velikost pouzdra podle zápěstí, strojek i řemínek.</p>
<div class="row">{hero_btns}<a class="btn btn--g btn--lg" href="/kategorie/">Šperky a vše další</a></div>
<dl class="hero__stats"><div><dt>{n_txt}</dt><dd>hodinek a šperků</dd></div><div><dt>{st['shops']}</dt><dd>obchodů</dd></div><div><dt>denně</dt><dd>nové ceny</dd></div></dl></div>
<div class="hero__art"><img src="/img/ui/hero-1200.webp" srcset="/img/ui/hero-640.webp 640w, /img/ui/hero-1200.webp 1200w" sizes="(max-width:980px) 92vw, 620px" alt="Hodinářský pracovní stůl s náramkovými hodinkami, lupou a prstenem" width="1200" height="800" fetchpriority="high"></div></div></section>
<div class="wrap"><section class="sec"><div class="sec__h"><h2>Nejhledanější kategorie</h2><a href="/kategorie/">Všechny kategorie →</a></div>{tiles}</section>
<section class="sec"><div class="sec__h"><h2>Hodinky ve více obchodech najednou</h2><a href="/panske-hodinky/">Pánské hodinky →</a></div>{row(hot)}</section>
{f'<section class="sec"><div class="sec__h"><h2>Nejhledanější značky</h2><a href="/znacky/">Všechny značky →</a></div>{brand_chips}</section>' if brand_chips else ''}
{f'<section class="sec"><div class="sec__h"><h2>Hodinky podle strojku a stylu</h2></div>{picks}</section>' if wh else ''}
{f'<section class="sec"><div class="sec__h"><h2>Hodinky ve slevě</h2><a href="/slevy/">Všechny slevy →</a></div>{row(sale)}</section>' if sale else ''}
{f'<section class="sec"><div class="sec__h"><h2>A k hodinkám šperky</h2><a href="/sperky/">Všechny šperky →</a></div>{row(jewels)}</section>' if jewels else ''}
{f'<section class="sec"><div class="sec__h"><h2>Šperky podle kovu a kamene</h2></div>{jpicks}</section>' if jh else ''}
{shop_strip}
{guides_sec}
<section class="sec how"><h2>Jak Vteřinka funguje</h2><ol class="steps"><li><h3>Změřte zápěstí</h3><p>Proužkem papíru v místě, kde budou hodinky ležet, těsně u zápěstní kůstky. Ve filtru pak nastavíme průměr pouzdra, který se na takovém zápěstí obvykle nosí.</p></li>
<li><h3>Porovnejte obchody</h3><p>Stejný model podle referenčního čísla nebo EAN dáme vedle sebe od nejlevnějšího. Vidíte i nejnižší cenu za posledních 30 dní.</p></li>
<li><h3>Kupte v e‑shopu</h3><p>Odkaz vás pošle rovnou do obchodu. Platíte tam a za stejnou cenu jako bez nás.</p></li></ol></section></div>"""
    ld = [{"@context": "https://schema.org", "@type": "WebSite", "name": "Vteřinka", "alternateName": "vterinka.cz", "url": BASE + "/",
           "potentialAction": {"@type": "SearchAction", "target": BASE + "/hledat/?q={q}", "query-input": "required name=q"}},
          {"@context": "https://schema.org", "@type": "Organization", "name": "Vteřinka", "url": BASE + "/", "logo": BASE + "/favicon-512.png"}]
    return S.layout("/", "Hodinky a šperky – srovnání cen z českých e‑shopů | Vteřinka", f"Srovnání cen hodinek a šperků z {st['shops']} českých e‑shopů: pánské a dámské hodinky Prim, Casio, Seiko, Citizen, Tissot, prsteny, náušnice a náramky.",
                    body, jsonld=ld, preload_img=("/img/ui/hero-1200.webp", "/img/ui/hero-640.webp 640w, /img/ui/hero-1200.webp 1200w", "(max-width:980px) 92vw, 620px"), full=True)


def redirects_file(seen, superseded=None):
    """Old vterinka.cz URLs -> new pages. A target that does not exist in this build falls back to its parent / home.
    `superseded`: family landings replaced by a subcategory (and their pages 2-5) -> the subcategory."""
    rules, src_seen = [], set()
    for src, to in (superseded or {}).items():
        for page in [""] + [f"strana-{i}/" for i in range(2, 6)]:
            if src + page not in seen:
                rules.append(f"{src}{page} {to} 301")
                src_seen.add(src + page)
    if not (APP / "data/redirects.txt").exists():
        return "# Generated by build.py.\n" + "\n".join(rules) + "\n" if rules else ""
    for l in (APP / "data/redirects.txt").read_text().splitlines():
        if not l.strip() or l.startswith("#"):
            continue
        src, to, code = l.split()
        if src in src_seen or src in seen:
            continue
        src_seen.add(src)
        if src.startswith("/produkt/") and to not in seen:        # a dead product's category left: nearest listing, never home
            to = stub_target(to.strip("/"), src.split("/")[2], seen)[0]
        while to != "/" and to not in seen and not to.endswith((".xml", ".txt")):      # sitemap_index.xml etc. are files, not pages
            to = to.rstrip("/").rsplit("/", 1)[0] + "/"
        rules.append(f"{src} {to} {code}")
    static = [r for r in rules if "*" not in r.split()[0]]
    dyn = [r for r in rules if "*" in r.split()[0]]
    if len(static) > 2000 or len(dyn) > 100:
        sys.exit("too many _redirects rules")
    return "# Generated by build.py (static rules first).\n" + "\n".join(static + dyn) + "\n"


def write_search(out, products, by_room, by_cat, brands, brand_name, landings=()):
    """Header suggestions (rooms, categories, hubs, brands: small, loaded on focus) + a product index split by the first two
    letters of each word, so one query loads one small file."""
    sug = [[X.ROOMS[r][0], f"/{r}/", "oddělení"] for r in X.TOP if by_room.get(r)]
    sug += [[cat_name(k), f"/{k}/", "kategorie"] for k in X.CATS if by_cat.get(k)]
    sug += [[cat_name(k), f"/{k}/", "kategorie"] for k in SC.SUBCATS if len(by_cat.get(k, [])) >= MIN_CAT]
    sug += [[L["h1"], L["path"], "výběr"] for L in landings if L["index"] and L["n"] >= 15][:1500]
    sug += [[brand_name[b], f"/znacky/{b}/", "značka"] for b in sorted(brands, key=lambda b: -len(brands[b]))]
    out.write("data/sug.json", json.dumps(sug, ensure_ascii=False, separators=(",", ":")))
    # nearest-page index for the client-side 404 (rooms, categories, brands, big hubs; no thin selections)
    r404 = [[n, u] for n, u, k in sug if k != "výběr"] + [[n, u] for n, u, k in sug if k == "výběr"][:400]
    out.write("data/r404.json", json.dumps(r404, ensure_ascii=False, separators=(",", ":")))
    buckets = defaultdict(list)
    for p in products:
        if not p["page"]:
            continue
        row = [p["name"], p["slug"], p["price"], len(p["offers"]), R.img_url(p["img"])]
        keys = {w[:2] for w in re.findall(r"[a-z0-9]+", X.slugify(p["name"]).replace("-", " ")) if len(w) >= 2}
        for k in keys:
            buckets[k].append(row)
    for k, rows in buckets.items():
        out.write(f"data/s/{k}.json", json.dumps(rows[:4000], ensure_ascii=False, separators=(",", ":")))


def llms_txt(stats, by_room):
    lines = ["# Vteřinka (vterinka.cz)", "", f"> Srovnávač cen hodinek a šperků z {stats['shops']} českých e-shopů ({stats['products']} kusů, ceny aktualizujeme denně). Jen klasické hodinky, bez chytrých hodinek.", "",
             "## Kategorie"] + [f"- [{X.CATS[k][0]}]({BASE}/{k}/)" for k in X.CATS] + \
            ["", "## O webu", f"- [Jak srovnáváme]({BASE}/jak-srovnavame/)", f"- [Obchody]({BASE}/obchody/)"]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()

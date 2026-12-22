#!/usr/bin/env python3
"""Deploy dist/ as Workers static assets — no Worker script anywhere, so no request is ever billed.

    python3 scripts/deploy.py staging       # one Worker "vterinka-staging" on workers.dev (noindex build, must fit one Worker)
    python3 scripts/deploy.py production    # main Worker on vterinka.cz/* (+ www) and, if needed, shard Workers

Workers Free (since 22. 12. 2026): a Worker version holds at most 20 000 files, and the account has no room for new
Workers. So the site lives in the Workers that already exist: the main one (everything except /produkt/ and /data/) and
the shard Workers SHARDS. /data/* and the product pages /produkt/<prefix>… are packed into the shards (a prefix is the
first character of the slug, or the first two/three when one character alone would not fit); each shard gets routes
vterinka.cz/data/* or vterinka.cz/produkt/<prefix>* (more specific routes win over vterinka.cz/*). Every shard is assets-only too.
The plan is checked BEFORE anything is uploaded: a Worker over LIMIT files or more shards than exist stops the deploy
(build.py keeps the site inside the budget; `deploy.py production --check` only prints the plan).
Needs CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID in the environment (GitHub secrets). Prints no secrets.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
DIST = APP / "dist"
LIMIT = int(os.environ.get("VT_FILE_LIMIT", "18500"))       # Workers Free: 20 000 files per version (margin for _headers etc.)
SHARDS = [f"vterinka-s{i:02d}" for i in range(int(os.environ.get("VT_SHARDS", "1")))]   # existing Workers only: never create one
MAIN = "vterinka"
WRANGLER = "wrangler@4.151.3"
ZONE = "vterinka.cz"


def count(d):
    return sum(1 for p in d.rglob("*") if p.is_file())


FORBIDDEN = ("main", "d1_databases", "kv_namespaces", "r2_buckets", "durable_objects", "queues", "services", "ai", "browser",
             "vectorize", "hyperdrive", "analytics_engine_datasets", "triggers", "cron", "workflows")


def wrangler(cfg, name, cmd=("deploy",), capture=False):
    """Cost guard: this site must stay assets-only (no Worker script, no D1/KV/R2/AI binding, no cron) — static asset
    requests are free, anything with code or storage is billed on the shared Cloudflare account."""
    bad = [k for k in FORBIDDEN if k in cfg]
    if bad:
        sys.exit(f"refusing to deploy {name}: billed features in config: {bad}")
    if set(cfg.get("assets", {})) - {"directory", "html_handling", "not_found_handling"}:
        sys.exit(f"refusing to deploy {name}: unexpected assets options")
    path = APP / f".wrangler-{name}.json"
    path.write_text(json.dumps(cfg, indent=1))
    r = subprocess.run(["npx", "--yes", WRANGLER, *cmd, "--config", str(path)], cwd=APP, capture_output=capture, text=capture)
    path.unlink(missing_ok=True)
    if capture:
        print(r.stdout[-3000:], r.stderr[-2000:], sep="\n")
    return r


def cf_api(method, path, body=None):
    """Cloudflare API with the deploy token (zone read + Workers routes edit). Returns the parsed JSON, errors included."""
    req = urllib.request.Request("https://api.cloudflare.com/client/v4" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"], "Content-Type": "application/json",
                                          "User-Agent": "vterinka-deploy"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return json.load(e)


def sync_routes(shard_dirs):
    """Point every vterinka.cz/produkt/<char>* route at the shard that now holds that character, in place.

    `wrangler triggers deploy` cannot move a route from one Worker to another ("Can't deploy routes that are assigned to
    another worker"): on 16. 11. 2026 a new fifth shard shifted the characters, the routes stayed on the old shards and
    product pages answered 404. Updating the existing route's script is a single atomic change per route; routes of
    characters that went back to the main Worker are deleted. Returns a list of error texts."""
    zone = cf_api("GET", f"/zones?name={ZONE}")["result"][0]["id"]
    have = {r["pattern"]: r for r in cf_api("GET", f"/zones/{zone}/workers/routes?per_page=1000")["result"]}
    want = {f"{ZONE}/{u}*": name for name, _, units in shard_dirs for u in units}
    jobs = []
    for pattern, script in want.items():
        r = have.get(pattern)
        if r is None:
            jobs.append(("POST", f"/zones/{zone}/workers/routes", {"pattern": pattern, "script": script}))
        elif r.get("script") != script:
            jobs.append(("PUT", f"/zones/{zone}/workers/routes/{r['id']}", {"pattern": pattern, "script": script}))
    for pattern, r in have.items():
        if pattern.startswith((f"{ZONE}/produkt/", f"{ZONE}/data/")) and pattern not in want:
            jobs.append(("DELETE", f"/zones/{zone}/workers/routes/{r['id']}", None))
    with ThreadPoolExecutor(max_workers=8) as pool:
        res = list(pool.map(lambda j: (j, cf_api(*j)), jobs))
    errs = [f"route {j[0]} {(j[2] or {}).get('pattern', j[1])}: {r.get('errors')}" for j, r in res if not r.get("success")]
    print(f"routes: {sum(1 for j in jobs if j[0] == 'PUT')} moved, {sum(1 for j in jobs if j[0] == 'POST')} added, "
          f"{sum(1 for j in jobs if j[0] == 'DELETE')} removed, {len(errs)} errors")
    return errs


def upload(cfg, name):
    """Upload a new version WITHOUT serving it (the slow part: tens of thousands of files). Returns its version id, or
    None when the Worker does not exist yet (first deploy of a new shard)."""
    r = wrangler(cfg, name, ("versions", "upload", "--message", "vterinka build"), capture=True)
    m = re.search(r"Worker Version ID:\s*([0-9a-f-]{36})", (r.stdout or "") + (r.stderr or ""))
    if r.returncode or not m:
        out = (r.stderr or "") + (r.stdout or "")
        if re.search(r"does not (yet )?exist|10007", out):     # wrangler 4.151: "...a Worker that does not yet exist"
            return None
        sys.exit(f"version upload of {name} failed")
    return m.group(1)


def activate(cfg, name, version):
    """Serve the uploaded version (about a second). Returns an error text or None (runs in threads: no sys.exit here)."""
    for attempt in range(4):      # 19. 11. 2026: a version uploaded seconds ago was "not found" (code 100146) - the API catches up
        if not wrangler(cfg, name, ("versions", "deploy", f"{version}@100%", "--yes", "--message", "vterinka build")).returncode:
            return None
        time.sleep(15 * (attempt + 1))
    return f"activating {name} failed"


def routes(cfg, name):
    """Apply the Worker's routes (vterinka.cz/produkt/<char>*); unchanged routes are a no-op."""
    if wrangler(cfg, name, ("triggers", "deploy")).returncode:
        return f"routes of {name} failed"
    return None


def base_cfg(name, directory):
    return {"name": name, "compatibility_date": "2026-10-01", "preview_urls": False, "observability": {"enabled": False},
            "assets": {"directory": str(directory), "html_handling": "auto-trailing-slash", "not_found_handling": "404-page"}}


EXTRA = 3          # files every shard gets besides its units: 404.html, _headers, _redirects


def units_of(dist):
    """Movable units -> file count: "data/" (all of /data/) and "produkt/<prefix>" groups of product pages. A first
    character whose pages do not fit one shard is split into two-character prefixes (and so on), so no unit is ever
    bigger than a shard. Units never overlap: a split character has no route of its own."""
    prod = dist / "produkt"
    names = sorted(p.name for p in prod.iterdir() if p.is_dir()) if prod.is_dir() else []
    return units_from({n: count(prod / n) for n in names}, count(dist / "data") if (dist / "data").is_dir() else 0)


def units_from(sizes, data_files):
    """units_of() on counts: sizes = {product directory name: files}."""
    room = LIMIT - EXTRA
    piece = room // 3                  # smaller units pack tighter (the shard filled to ~90 %); a split costs a few routes
    units = {}
    if data_files:
        units["data/"] = data_files
    names = sorted(sizes)

    def split(prefix, members):
        total = sum(sizes[n] for n in members)
        if total <= piece or len(prefix) >= 4:
            units["produkt/" + prefix] = total
            return
        by = {}
        for n in members:
            by.setdefault(n[:len(prefix) + 1], []).append(n)
        for sub, ms in sorted(by.items()):
            if len(sub) == len(prefix):            # a slug that IS the prefix (a 1-3 character slug): its own exact unit
                units["produkt/" + sub + "/"] = sum(sizes[n] for n in ms)
            else:
                split(sub, ms)

    by_char = {}
    for n in names:
        by_char.setdefault(n[0], []).append(n)
    for ch, ms in sorted(by_char.items()):
        split(ch, ms)
    return units


def plan(units, n_shards):
    """First-fit decreasing into at most n_shards bins of LIMIT - EXTRA files. Returns [[unit, ...], ...] or None."""
    room = LIMIT - EXTRA
    bins, fill = [[] for _ in range(n_shards)], [0] * n_shards
    for u, c in sorted(units.items(), key=lambda kv: (-kv[1], kv[0])):
        if c > room:
            return None
        i = next((i for i in range(n_shards) if fill[i] + c <= room), None)
        if i is None:
            return None
        bins[i].append(u)
        fill[i] += c
    return [sorted(b) for b in bins]


def check_plan(dist=DIST):
    """Count everything and decide the split without touching dist/. Exits (before any upload) when it cannot fit."""
    total = count(dist)
    units = units_of(dist)
    main_files = total - sum(units.values())
    if units.get("data/") and main_files + units["data/"] <= LIMIT - 50:    # room in the main Worker: /data/ stays there
        main_files += units.pop("data/")
    shards = plan(units, len(SHARDS))
    print(f"dist: {total} files; main {MAIN}: {main_files} (limit {LIMIT}); movable: {sum(units.values())} files in {len(units)} units, "
          f"{len(SHARDS)} shard Workers")
    if shards is not None:
        for name, b in zip(SHARDS, shards):
            print(f"  {name}: {sum(units[u] for u in b) + (EXTRA if b else 0)} files, {len(b)} routes ({', '.join(b[:6])}{' …' if len(b) > 6 else ''})")
    errs = []
    if main_files > LIMIT:
        errs.append(f"main Worker {MAIN} would hold {main_files} files > {LIMIT}")
    if shards is None:
        errs.append(f"{sum(units.values())} movable files do not fit {len(SHARDS)} existing shard Workers of {LIMIT} (no new Workers on this account)")
    if errs:
        sys.exit("DEPLOY STOPPED before upload: " + "; ".join(errs) + " - lower VT_PRODUCT_BUDGET / VT_STUB_CAP")
    return units, shards


def main():
    env = sys.argv[1] if len(sys.argv) > 1 else "staging"
    if env == "staging":
        total = count(DIST)
        print(f"dist: {total} files")
        if total > LIMIT:
            sys.exit(f"staging must fit one Worker ({total} > {LIMIT}); build with VT_MAX_PRODUCTS")
        cfg = base_cfg("vterinka-staging", DIST)
        cfg["workers_dev"] = True
        wrangler(cfg, "vterinka-staging")
        return
    units, shards = check_plan()
    if "--check" in sys.argv:
        return
    shard_dirs = []
    for name, b in zip(SHARDS, shards):
        if not b:
            continue
        d = APP / f"dist-{name}"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        for u in b:
            if u == "data/":
                shutil.move(str(DIST / "data"), d / "data")
                continue
            (d / "produkt").mkdir(exist_ok=True)
            pre = u[len("produkt/"):]
            for p in list((DIST / "produkt").glob(f"{pre.rstrip('/')}*" if not pre.endswith("/") else pre.rstrip("/"))):
                if pre.endswith("/") or p.name.startswith(pre):
                    shutil.move(str(p), d / "produkt" / p.name)
        shutil.copy(DIST / "404.html", d / "404.html")
        shutil.copy(DIST / "_headers", d / "_headers")
        if (DIST / "_redirects").exists():          # product 301s (/produkt/<old slug>/ -> category) are answered by the shard
            shutil.copy(DIST / "_redirects", d / "_redirects")
        shard_dirs.append((name, d, b))
    for name, d, _ in [(MAIN, DIST, None)] + shard_dirs:
        n = count(d)
        if n > LIMIT:
            sys.exit(f"DEPLOY STOPPED before upload: {name} holds {n} files > {LIMIT}")
    left = [p.name for p in (DIST / "produkt").iterdir()] if (DIST / "produkt").is_dir() else []
    if left:
        sys.exit(f"DEPLOY STOPPED before upload: {len(left)} product pages not assigned to a shard (e.g. {left[:3]})")
    print(f"sharded: {len(shard_dirs)} shard Workers, main keeps {count(DIST)} files")
    # Two phases, so visitors never see a half-deployed site (13. 11. 2026: a deploy of 20+ minutes showed new listings
    # linking to product pages the shards did not have yet, and the other order showed pages without their new CSS):
    #   1. upload every Worker's new version without serving it (the slow part),
    #   2. switch them all within seconds - main first, because it alone serves /assets/ and an /assets/ 404 is cached
    #      for a year; it also still carries the previous CSS/JS (build state), so old pages keep their styles.
    main_cfg = base_cfg(MAIN, DIST)
    main_cfg["workers_dev"] = False
    main_cfg["routes"] = [{"pattern": f"{ZONE}/*", "zone_name": ZONE}, {"pattern": f"www.{ZONE}/*", "zone_name": ZONE}]
    workers = [(MAIN, main_cfg)]
    for name, d, _ in shard_dirs:
        cfg = base_cfg(name, d)
        cfg["workers_dev"] = False
        workers.append((name, cfg))          # no routes here: sync_routes() moves them through the API after the switch
    t0 = time.time()
    versions = []
    for name, cfg in workers:
        version = upload(cfg, name)
        if version is None:                  # Workers Free account at 100/100 Workers: never create one, stop instead
            sys.exit(f"Worker {name} does not exist - this deploy only uses existing Workers")
        versions.append((name, cfg, version))
    print(f"phase 1: {len(versions)} versions uploaded in {time.time() - t0:.0f}s, nothing served yet")
    # phase 2: main alone first (~1 s; it serves /assets/), then every shard at the same moment, then the routes.
    # Sequential switching took 28 s on 13. 11.; this way new listings and new product pages go live ~2 s apart.
    t1 = time.time()
    (mname, mcfg, mver), rest = versions[0], versions[1:]
    err = activate(mcfg, mname, mver)
    if err:
        sys.exit(err)
    with ThreadPoolExecutor(max_workers=max(1, len(rest))) as pool:
        errs = list(pool.map(lambda w: activate(w[1], w[0], w[2]), rest))
    print(f"phase 2: all Workers serve the new build {time.time() - t1:.1f}s after the first switch")
    errs += sync_routes(shard_dirs)          # right after the switch: a moved prefix is unreachable for seconds only
    errs.append(routes(mcfg, mname))          # vterinka.cz/* + www (unchanged: a no-op)
    errs = [e for e in errs if e]
    if errs:
        sys.exit("; ".join(errs))
    print(f"phase 2 done in {time.time() - t1:.1f}s (routes included)")


if __name__ == "__main__":
    main()

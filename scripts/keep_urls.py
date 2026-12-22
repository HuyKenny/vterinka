#!/usr/bin/env python3
"""Write data/keep-urls.txt: product slugs worth a file under the Workers Free budget, most valuable first.

    python3 scripts/keep_urls.py GSC_PAGES.json [404_REPORT.json ...]

GSC_PAGES.json: [[url, clicks, impressions], ...] (Search Console, dimension page, last ~180 days; fetched outside this
repo, the service account key never comes here). 404_REPORT.json: the workspace 404 inventory ({"rows": [{"path",
"cf_hits"}]}). Output holds slugs only - public URLs, no numbers. build.py keeps these products whenever they are in a
feed, and gives a redirect page to the category to the ones that are not.
"""
import json
import re
import sys
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
RX = re.compile(r"^(?:https?://[^/]+)?/produkt/([a-z0-9][a-z0-9-]{0,200})/?$")


def main():
    score = {}
    for url, clicks, imps in json.load(open(sys.argv[1])):
        m = RX.match(url)
        if m:
            score[m.group(1)] = max(score.get(m.group(1), (0, 0, 0)), (clicks, imps, 0))
    for f in sys.argv[2:]:
        for r in json.load(open(f)).get("rows", []):
            m = RX.match(r.get("path", ""))
            if m and r.get("kind", "real") == "real":
                c, i, h = score.get(m.group(1), (0, 0, 0))
                score[m.group(1)] = (c, i, h + int(r.get("cf_hits") or 0))
    rows = sorted(score, key=lambda s: (-score[s][0], -score[s][1], -score[s][2], s))
    (APP / "data/keep-urls.txt").write_text("# product slugs with Google clicks/impressions, then 404 hits (scripts/keep_urls.py)\n" + "\n".join(rows) + "\n")
    print(f"{len(rows)} slugs ({sum(1 for s in rows if score[s][1])} with impressions)")


if __name__ == "__main__":
    main()

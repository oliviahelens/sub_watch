"""Save real data.wa.gov responses for the tests. Run from the repo root:

    .venv/bin/python -m scripts.capture_fixtures

Business names are left out of the query because this repository is public. If you
recapture, the records will have moved on: update NOW and the expectations in tests.
"""
import json
import pathlib
from datetime import datetime, timezone

import httpx

from app import feed

LICENSES = """HANDYCS747LQ FOXPLPHA644R KENNEEL752BS CHPCO**055MC JJCONP*099PA RICHOHL821DT AGFLOFL844OW
DOVELL*795BG 4DELEEL841OM ACEWOWI789M6 DESERLL867D8 BRANDAC773DO CUTTIEF995KD KKYCOCL871OP ACORNSI883JP
JUANHH*839MG 1AQUAAM831PC 1PROPPP783NT NEATPPL817KA 4749NI*803P4 LISTPLP783DB ADVANLL000BG JPSPAP*869LL
LEWONSL802JL ZZZZZZZ000ZZ""".split()

for name, dataset in (("general", feed.GENERAL), ("insurance", feed.INSURANCE), ("bond", feed.BOND)):
    params = {"$select": dataset.columns.replace(",businessname", ""),
              "$where": f"{feed.LIC} in({','.join(repr(x) for x in LICENSES)})", "$limit": 5000}
    r = httpx.get(f"{feed.BASE}{dataset.id}.json", params=params, timeout=30).raise_for_status()
    n = httpx.get(f"{feed.BASE}{dataset.id}.json", params={"$select": "count(*) as n"}, timeout=30).raise_for_status()
    saved = {"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "url": str(r.url),
             "last_modified": r.headers["last-modified"], "count": n.json(), "rows": r.json()}
    pathlib.Path(f"tests/fixtures/{name}.json").write_text(json.dumps(saved, indent=1) + "\n")
    print(name, len(saved["rows"]), saved["last_modified"], saved["count"])

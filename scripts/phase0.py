"""Phase 0: measure coverage of L&I open data and write a 50-license comparison CSV.

Standard library only. Reads data.wa.gov (public open data API). It does NOT call
L&I's Verify site: that site's access agreement restricts commercial use, so the
CSV carries lookup URLs for a person to open instead. See docs/data.md.

    python3 scripts/phase0.py            # writes out/phase0_sample.csv
"""
import csv
import json
import pathlib
import random
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

GENERAL, BOND, INSURANCE = "m8qx-ubtq", "bzff-4fmt", "ciwg-agsx"
PACIFIC = ZoneInfo("America/Los_Angeles")
SEED = 20261225
OUT = pathlib.Path(__file__).resolve().parent.parent / "out" / "phase0_sample.csv"
LIC = "contractorlicensenumber"


def get(url):
    with urllib.request.urlopen(url, timeout=120) as r:
        return json.load(r)


def soda(dataset, **params):
    query = urllib.parse.urlencode({f"${k}": v for k, v in params.items()})
    return get(f"https://data.wa.gov/resource/{dataset}.json?{query}")


def refreshed_at(dataset):
    ts = get(f"https://data.wa.gov/api/views/{dataset}.json")["rowsUpdatedAt"]
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(PACIFIC)


def day(value):
    return (value or "")[:10]


def in_force_insurance(row, today):
    """Cover ends at the start of its expiry date. A blank expiry is unknown, so not in force."""
    cancel = day(row.get("canceldate"))
    return day(row.get("expirationdate")) > today and (not cancel or cancel > today)


def verify_url(ubi, lic):
    return "https://secure.lni.wa.gov/verify/Detail.aspx?" + urllib.parse.urlencode(
        {"UBI": ubi, "LIC": lic, "SAW": ""})


def pct(n, d):
    return f"{n:,} of {d:,} ({n / d:.2%})"


def main():
    today = datetime.now(PACIFIC).date().isoformat()
    week_ago = (datetime.now(PACIFIC).date() - timedelta(days=7)).isoformat()
    datasets = (GENERAL, BOND, INSURANCE)
    before = {d: refreshed_at(d) for d in datasets}

    with ThreadPoolExecutor(3) as pool:
        g = pool.submit(soda, GENERAL, limit=500000, order=LIC, select=(
            f"{LIC},contractorlicensetypecode,contractorlicensestatus,contractorlicensesuspenddate"))
        b = pool.submit(soda, BOND, limit=500000, order=":id", select=f"{LIC},bondexpirationdate")
        i = pool.submit(soda, INSURANCE, limit=500000, order=":id",
                        select=f"{LIC},expirationdate,canceldate,lastupdatedate")
        general, bonds, policies = g.result(), b.result(), i.result()

    # --- coverage -----------------------------------------------------------
    ins, bond = defaultdict(list), defaultdict(list)
    for r in policies:
        ins[r[LIC]].append(r)
    for r in bonds:
        bond[r[LIC]].append(r)
    groups = defaultdict(list)
    for r in general:
        groups[r["contractorlicensestatus"], r["contractorlicensetypecode"]].append(r[LIC])

    print("Refreshed (Pacific):", {d: f"{t:%Y-%m-%d %H:%M}" for d, t in before.items()})
    print("Rows:", len(general), "licenses |", len(bonds), "bonds |", len(policies), "policies")
    for code in ("CC", "EC", "PC", "LC"):
        lics = groups["ACTIVE", code]
        print(f"ACTIVE {code}: no insurance row {pct(sum(x not in ins for x in lics), len(lics))}"
              f" | no bond row {pct(sum(x not in bond for x in lics), len(lics))}")
    cc = groups["ACTIVE", "CC"]
    current = {x: sum(in_force_insurance(r, today) for r in ins[x]) for x in cc if x in ins}
    print("ACTIVE CC with >1 policy row:", pct(sum(len(ins[x]) > 1 for x in current), len(cc)))
    print("ACTIVE CC with >1 in-force policy:", pct(sum(n > 1 for n in current.values()), len(cc)))
    by_status = Counter()
    for (status, _), lics in groups.items():
        by_status[status, "all"] += len(lics)
        by_status[status, "ins"] += sum(x in ins for x in lics)
        by_status[status, "bond"] += sum(x in bond for x in lics)
    for status in ("ACTIVE", "SUSPENDED", "EXPIRED"):
        print(f"{status}: {by_status[status, 'ins']:,} with insurance rows, "
              f"{by_status[status, 'bond']:,} with bond rows, of {by_status[status, 'all']:,}")
    print("Policies listed with an expiry before today:",
          sum(bool(day(r.get("expirationdate"))) and day(r["expirationdate"]) < today for r in policies))
    print("Newest suspension date:", max(day(r.get("contractorlicensesuspenddate")) for r in general),
          "| newest policy update:", max(day(r["lastupdatedate"]) for r in policies))

    # --- sample ---------------------------------------------------------------
    rng = random.Random(SEED)
    chosen = {}

    def pick(label, pool_, n):
        for x in rng.sample(sorted(set(pool_) - chosen.keys()), n):
            chosen[x] = label

    suspended_recent = [r[LIC] for r in general if r["contractorlicensestatus"] == "SUSPENDED"
                        and day(r.get("contractorlicensesuspenddate")) >= week_ago]
    updated_recent = [x for x in current if any(day(r["lastupdatedate"]) >= week_ago for r in ins[x])]
    pick("active: no insurance row", [x for x in cc if x not in ins], 2)
    pick("active: no bond row", [x for x in cc if x not in bond], 2)
    pick("active: several in-force policies", [x for x, n in current.items() if n > 1], 4)
    pick("active: insurance updated in last 7 days", updated_recent, 5)
    pick("active: random construction", cc, 9)
    pick("active: random electrical", groups["ACTIVE", "EC"], 5)
    pick("active: random plumbing", groups["ACTIVE", "PC"], 3)
    pick("suspended: in last 7 days", suspended_recent, 5)
    pick("suspended: random", [x for (s, _), v in groups.items() if s == "SUSPENDED" for x in v], 5)
    pick("expired: random", [x for (s, _), v in groups.items() if s == "EXPIRED" for x in v], 10)
    assert len(chosen) == 50

    where = f"{LIC} in({','.join(repr(x) for x in chosen)})"
    detail = {d: defaultdict(list) for d in datasets}
    for d in datasets:
        for r in soda(d, where=where, limit=5000):
            detail[d][r[LIC]].append(r)
    checked = datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M %Z")
    if {d: refreshed_at(d) for d in datasets} != before:
        raise SystemExit("A dataset was reloaded during this run; results may be mixed. Run again.")

    rows = []
    for x, label in chosen.items():
        (lic,) = detail[GENERAL][x]
        rows.append({
            "sample_group": label, "license_number": x, "business_name": lic["businessname"],
            "license_type": lic["contractorlicensetypecodedesc"],
            "data_license_status": lic["contractorlicensestatus"],
            "data_license_expires": day(lic["licenseexpirationdate"]),
            "data_suspended_on": day(lic.get("contractorlicensesuspenddate")),
            "data_insurance": " || ".join(
                f"{r['insurancecompany']} #{r['insurancepolicyno']} ${float(r['insuranceamt']):,.0f}"
                f" expires {day(r.get('expirationdate')) or 'BLANK'}"
                + (f" CANCELED {day(r['canceldate'])}" if r.get("canceldate") else "")
                for r in detail[INSURANCE][x]) or "NO ROWS",
            "data_open_bonds": " || ".join(
                f"{r['bondfirmname']} #{r['bondaccountid']} ${float(r['bondamt']):,.0f}"
                f" from {day(r['bondeffectivedate'])}"
                for r in detail[BOND][x] if r.get("bondexpirationdate") == "Until Canceled")
            or ("NO OPEN BOND" if detail[BOND][x] else "NO ROWS"),
            "data_checked_at": checked, "official_lookup_url": verify_url(lic["ubi"], x),
            "official_license_ok(Y/N)": "", "official_insurance_ok(Y/N)": "",
            "official_bond_ok(Y/N)": "", "notes": "",
        })
    OUT.parent.mkdir(exist_ok=True)
    with OUT.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, rows[0].keys())
        w.writeheader()
        w.writerows(rows)
    print("Wrote", OUT, len(rows), "rows", dict(Counter(r["data_license_status"] for r in rows)))


if __name__ == "__main__":
    main()

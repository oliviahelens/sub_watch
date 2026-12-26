"""Look up licenses in L&I's open data on data.wa.gov and build a report.

L&I reloads each dataset several times a day by recreating every row, which takes
a minute or more. To avoid reading a half-loaded table, each lookup is paired with
a row count and both must come from the same version of the data.
"""
import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

from . import status

log = logging.getLogger(__name__)
PACIFIC = ZoneInfo("America/Los_Angeles")
BASE = "https://data.wa.gov/resource/"
LIC = "contractorlicensenumber"
STALE_AFTER = timedelta(hours=36)
RETRY_SECONDS = 2


@dataclass(frozen=True)
class Dataset:
    id: str
    columns: str   # named explicitly, so a renamed column is an error and not a blank
    min_rows: int  # about 90% of the rows seen in December 2026


GENERAL = Dataset("m8qx-ubtq", f"{LIC},businessname,contractorlicensetypecode,contractorlicensetypecodedesc,"
                  "contractorlicensestatus,licenseexpirationdate,contractorlicensesuspenddate,ubi", 145_000)
INSURANCE = Dataset("ciwg-agsx", f"{LIC},insurancecompany,effectivedate,expirationdate,canceldate", 69_000)
BOND = Dataset("bzff-4fmt", f"{LIC},bondfirmname,bondeffectivedate,bondexpirationdate,bondcanceldate", 159_000)


class FeedError(Exception):
    pass


@dataclass
class Row:
    license_number: str
    name: str
    kind: str
    license: status.Status
    insurance: status.Status
    bond: status.Status
    official_url: str


@dataclass
class Report:
    checked_at: datetime
    rows: list
    refreshed_at: datetime | None = None   # oldest of the datasets we could read
    notices: list = field(default_factory=list)


def official_url(license_number, ubi=""):
    if not ubi:
        return "https://secure.lni.wa.gov/verify/"
    query = urlencode({"UBI": ubi, "LIC": license_number, "SAW": ""})
    return f"https://secure.lni.wa.gov/verify/Detail.aspx?{query}"


async def _get(client, dataset, params):
    response = await client.get(f"{BASE}{dataset.id}.json", params=params)
    response.raise_for_status()
    return response.json(), response.headers["last-modified"]


async def _fetch_once(client, dataset, licenses):
    quoted = ",".join(f"'{x}'" for x in licenses)   # parse_licenses allows only A-Z 0-9 *
    (rows, version), (count, count_version) = await asyncio.gather(
        _get(client, dataset, {"$select": dataset.columns, "$where": f"{LIC} in({quoted})", "$limit": 5000}),
        _get(client, dataset, {"$select": "count(*) as n"}),
    )
    if version != count_version:
        raise FeedError(f"{dataset.id} changed while we were reading it")
    if int(count[0]["n"]) < dataset.min_rows:
        raise FeedError(f"{dataset.id} has only {count[0]['n']} rows")
    grouped = defaultdict(list)
    for row in rows:
        grouped[row[LIC]].append(row)
    return grouped, parsedate_to_datetime(version).astimezone(PACIFIC)


async def _fetch(client, dataset, licenses):
    """(rows by license, refresh time), or None if the data cannot be trusted."""
    for attempt in (1, 2):
        try:
            return await _fetch_once(client, dataset, licenses)
        except (httpx.HTTPError, FeedError, KeyError, IndexError, TypeError, ValueError) as error:
            log.warning("lookup failed (try %s) for %s: %s", attempt, dataset.id, error)
            if attempt == 1:
                await asyncio.sleep(RETRY_SECONDS)
    log.error("dataset unavailable: %s", dataset.id)
    return None


def build_report(licenses, general, insurance, bond, now):
    """Each dataset argument is what _fetch returned, or None."""
    today = now.astimezone(PACIFIC).date()
    down = status.Status(status.DATA_UNAVAILABLE, detail=status.FEED_DOWN)
    rows = []
    for number in licenses:
        records = general[0].get(number, []) if general else []
        record = records[0] if len(records) == 1 else None
        if general is None or len(records) > 1:
            license_, record_known = down, False
        else:
            license_, record_known = status.license_status(record, today), True

        def cover(data, judge):
            if data is None or not record_known:
                return down
            return judge(record, data[0].get(number, []), today)

        rows.append(Row(
            license_number=number,
            name=(record or {}).get("businessname", ""),
            kind=(record or {}).get("contractorlicensetypecodedesc", "").capitalize(),
            license=license_,
            insurance=cover(insurance, status.insurance_status),
            bond=cover(bond, status.bond_status),
            official_url=official_url(number, (record or {}).get("ubi", "")),
        ))
    report = Report(now.astimezone(PACIFIC), rows)
    times = [d[1] for d in (general, insurance, bond) if d]
    if len(times) < 3:
        report.notices.append("Some state data is unavailable right now, so part of this report is missing. "
                              "Missing data does not mean a problem, and it does not mean all is well.")
    if times:
        report.refreshed_at = min(times)
        if now - report.refreshed_at > STALE_AFTER:
            report.notices.append("The state has not refreshed its data since "
                                  f"{status.fmt(report.refreshed_at)}. This report may be out of date.")
    return report


async def check(licenses, client=None, now=None):
    now = now or datetime.now(PACIFIC)
    if client is None:
        async with httpx.AsyncClient(timeout=20) as own:
            return await check(licenses, own, now)
    data = await asyncio.gather(*(_fetch(client, d, licenses) for d in (GENERAL, INSURANCE, BOND)))
    return build_report(licenses, *data, now)

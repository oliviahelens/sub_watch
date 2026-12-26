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
from typing import NamedTuple
from urllib.parse import urlencode

import httpx

from . import status

log = logging.getLogger(__name__)
PACIFIC = status.PACIFIC
BASE = "https://data.wa.gov/resource/"
LIC = "contractorlicensenumber"
STALE_AFTER = timedelta(hours=36)
RETRY_SECONDS = 2
CHUNK = 200   # licenses per request, to keep the address a reasonable length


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


class Table(NamedTuple):
    rows: dict              # license number -> records
    refreshed_at: datetime  # which version of the state's data this is
    count: int              # rows in the whole dataset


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
    def wanted(chunk):
        quoted = ",".join(f"'{x}'" for x in chunk)   # parse_licenses allows only A-Z 0-9 *
        return {"$select": dataset.columns, "$where": f"{LIC} in({quoted})", "$limit": 20_000}

    chunks = [licenses[i:i + CHUNK] for i in range(0, len(licenses), CHUNK)]
    (count, version), *parts = await asyncio.gather(
        _get(client, dataset, {"$select": "count(*) as n"}),
        *(_get(client, dataset, wanted(chunk)) for chunk in chunks))
    if any(v != version for _, v in parts):
        raise FeedError("the data changed while we were reading it")
    total = int(count[0]["n"])
    if total < dataset.min_rows:
        raise FeedError(f"only {total} rows, expected at least {dataset.min_rows}")
    grouped = defaultdict(list)
    for rows, _ in parts:
        for row in rows:
            grouped[row[LIC]].append(row)
    return Table(grouped, parsedate_to_datetime(version).astimezone(PACIFIC), total)


async def _fetch(client, dataset, licenses, errors=None):
    """A Table, or None if the data cannot be trusted."""
    for attempt in (1, 2):
        try:
            return await _fetch_once(client, dataset, licenses)
        except (httpx.HTTPError, FeedError, KeyError, IndexError, TypeError, ValueError) as error:
            reason = f"{dataset.id}: {type(error).__name__}: {str(error).splitlines()[0][:200] if str(error) else ''}"
            log.warning("lookup failed (try %s) %s", attempt, reason)
            if attempt == 1:
                await asyncio.sleep(RETRY_SECONDS)
    log.error("dataset unavailable: %s", dataset.id)
    if errors is not None:
        errors.append(reason)
    return None


async def fetch(licenses, client=None, errors=None):
    """(general, insurance, bond) tables. Any of them can be None."""
    if client is None:
        async with httpx.AsyncClient(timeout=20) as own:
            return await fetch(licenses, own, errors)
    return await asyncio.gather(*(_fetch(client, d, licenses, errors) for d in (GENERAL, INSURANCE, BOND)))


async def active_total(client=None):
    """How many licenses are ACTIVE statewide. A sudden swing means bad data, not real events."""
    if client is None:
        async with httpx.AsyncClient(timeout=20) as own:
            return await active_total(own)
    rows, _ = await _get(client, GENERAL, {"$select": "count(*) as n", "$where": "contractorlicensestatus='ACTIVE'"})
    return int(rows[0]["n"])


def build_report(licenses, general, insurance, bond, now):
    """Each dataset argument is a Table, or None if it could not be read."""
    today = now.astimezone(PACIFIC).date()
    down = status.Status(status.DATA_UNAVAILABLE, detail=status.FEED_DOWN)
    rows = []
    for number in licenses:
        records = general.rows.get(number, []) if general else []
        record = records[0] if len(records) == 1 else None
        if general is None or len(records) > 1:
            license_, record_known = down, False
        else:
            license_, record_known = status.license_status(record, today), True

        def cover(data, judge):
            if data is None or not record_known:
                return down
            return judge(record, data.rows.get(number, []), today)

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
    times = [d.refreshed_at for d in (general, insurance, bond) if d]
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
    return build_report(licenses, *await fetch(licenses, client), now)

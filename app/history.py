"""A customer's record of every check, as CSV."""
import csv
import io

from . import changes, notify, status

HEADER = ["checked at (Pacific)", "license number", "contractor", *(
    f"{part} {what}" for part in changes.PARTS for what in ("status", "end date", "note")),
    "insurer", "surety", "state data refreshed (UTC)", "record id"]


def _safe(value):
    """Stop spreadsheet programs from running a cell as a formula."""
    text = str(value or "")
    return f"'{text}" if text[:1] in "=+-@\t\r" and text else text


def write_csv(c, customer_id):
    """Yields text. Covers each license only while this customer was watching it."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(HEADER)
    rows = c.execute("""select distinct on (s.taken_at, s.license_number, s.id) s.* from snapshots s
                        join watched_licenses w on w.license_number = s.license_number
                             and s.taken_at >= w.added_at and (w.removed_at is null or s.taken_at <= w.removed_at)
                        where w.customer_id = %s order by s.taken_at desc, s.license_number, s.id""", (customer_id,))
    for s in rows:
        line = [status.clock(s["taken_at"]), s["license_number"], notify.name_of(s, "")]
        for part in changes.PARTS:
            found = s["statuses"][part]
            line += [found.get("label") or found["state"],
                     found.get("until") or ("until canceled" if found.get("until_canceled") else ""), found.get("detail")]
        line += ["; ".join(sorted({r.get("insurancecompany", "") for r in s["records"]["insurance"]})),
                 "; ".join(sorted({r.get("bondfirmname", "") for r in s["records"]["bond"]
                                   if not r.get("bondcanceldate")})), min(s["versions"].values()), s["id"]]
        writer.writerow([_safe(v) for v in line])
        yield out.getvalue()
        out.seek(0)
        out.truncate()
    yield out.getvalue()

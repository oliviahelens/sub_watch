# Washington L&I contractor data

Measured 25 December 2026 (Pacific) with `scripts/phase0.py`, which reproduces the
coverage figures. Items marked *(one-off)* came from ad hoc analysis the same day.

## Datasets

All on data.wa.gov, found through the portal's own catalog. Endpoint:
`https://data.wa.gov/resource/<id>.json`. Works without an app token (throttled by IP).

| Dataset | ID | Rows | Stated license |
|---|---|---|---|
| L&I Contractor License Data - General | `m8qx-ubtq` | 162,070 (one per license) | PDDL (public domain) |
| L&I Contractor License Data - Bond | `bzff-4fmt` | 177,040 | **None stated** |
| L&I Contractor License Data - Insurance | `ciwg-agsx` | 77,384 | Public Domain |
| L&I Contractor License - Principal Data | `4xk5-x9j6` | not needed | PDDL |
| L&I Contractor Authorized Signer Data | `s7ge-wicw` | not needed | Public Domain |

**Join key:** `contractorlicensenumber`, in all three. Always 12 characters, uppercase
letters, digits and `*`. Unique in General. `ubi` identifies a business and can cover
several licenses, so it is not a join key.

## Fields we need

- **General:** `businessname`, `contractorlicensetypecode` (`CC` construction, `EC`
  electrical, `PC` plumbing, `LC` elevator), `contractorlicensestatus`,
  `licenseeffectivedate`, `licenseexpirationdate`, `contractorlicensesuspenddate`,
  `specialtycode1desc`, `ubi` (for the lookup URL).
- **Insurance:** `insurancecompany`, `insurancepolicyno`, `insuranceamt`, `effectivedate`,
  `expirationdate`, `canceldate`, `lastupdatedate`.
- **Bond:** `bondfirmname`, `bondaccountid`, `bondamt`, `bondeffectivedate`,
  `bondexpirationdate` (text: `Until Canceled`, `MM/DD/YYYY`, or absent), `bondcanceldate`,
  `bondimpaired`.

General also holds addresses, phone numbers and owner names. We do not need them.

## Coverage of active licenses

| Type | Active | No insurance row | No bond row |
|---|---|---|---|
| Construction (general and specialty) | 68,468 | 22 (0.03%) | 285 (0.42%) |
| Plumbing | 2,211 | 0 | 21 (0.95%) |
| Electrical | 5,567 | **5,302 (95.24%)** | 235 (4.22%) |
| Elevator | 82 | 82 (100%) | 82 (100%) |

- Electrical: L&I's insurance filing page covers construction and electrical *telecom*
  contractors only. No row means "not filed with L&I", not "uninsured".
- 1,691 of the electrical licenses without insurance rows share a UBI with an insured
  active construction license *(one-off)*.
- No bond row does not mean no bond. L&I's lookup has a separate section for savings
  pledged in place of a bond, and that is not in the open data.
- Several policies: 7.68% of active construction licenses have more than one policy row,
  4.76% have more than one in force. 76% have more than one bond row, mostly history
  *(one-off)*.

## Traps

1. **Lapsed insurance disappears.** No listed policy has an expiry before today. None of
   the 9,821 suspended or 61,660 expired licenses has any insurance or bond row. A lapse
   shows up as a vanished row and usually a `SUSPENDED` license, with no reason given.
   We can only name the lapsed policy if we saved a snapshot beforehand.
2. **The 10% insurance test is close to automatic.** RCW 18.27.050 suspends a construction
   registration when its insurance ends, so active licenses are insured almost by
   definition. (Read in search excerpts, not at the source.)
3. **Bonds rarely have an expiry.** Open bonds say `Until Canceled`. Only 97 rows had a
   future `bondcanceldate` *(one-off)*.
4. **Reloads are not atomic, as far as row timestamps show.** Each refresh recreates every
   row in 20,000-row batches, 12-21 seconds apart, and the tables finish minutes apart.
   A query mid-reload might miss real rows. Compare `rowsUpdatedAt` on all three datasets
   before and after each run, check total row counts, and discard the run on any change.
5. **Ten statuses, not six:** ACTIVE, EXPIRED, SUSPENDED, RE-LICENSED, OUT OF BUSINESS,
   INACTIVE, SUPERCEDED (sic), PASSED AWAY, REVOKED DUE DEPT ERR, RESTORED FROM ARCHIVED.
   RE-LICENSED (9,286) appears to mean the contractor has moved to another license number.
6. **Old licenses drop out.** The oldest expired license here ended 1 December 2019; the
   official lookup still shows some older ones as ARCHIVED. "Not found" means "not in the
   open data".
7. **Bad dates exist:** 102 blank policy expiries, and years such as 5023 and 2224.
   Treat these as `data unavailable`, never as covered.

## Freshness

- **Stated:** three times a day. General 7:30 a.m., 12:15 p.m., 5:15 p.m.; Bond and
  Insurance 8:00 a.m., 12:15 p.m., 5:15 p.m.
- **Observed:** all three reloaded 12:33-12:39 p.m. on Christmas Day. The newest
  suspension and policy update were both dated the day before.
- **So:** changes in L&I's system seem to reach the open data within about a day. This is
  inferred from dates inside the data. Lag against the official lookup is **not measured**.
- **Before L&I knows:** for 2026 policy cancellations still listed, 2.7% were last updated
  more than 3 days after the cancel date *(one-off)*.

## Terms of use

- **data.wa.gov:** licenses as in the table. Ask L&I to confirm the Bond dataset.
- **L&I's own sites, including Verify:** the
  [Access Agreement](https://lni.wa.gov/agency/access-agreement/) says users will not "in
  any way exploit any information, software or other material for commercial purposes".
  **Do not query Verify from code.** Linking to it is welcomed by L&I's
  [content policy](https://lni.wa.gov/agency/content-policy/), which asks for a note to
  WebFeedback@Lni.wa.gov.

Lookup link format:
`https://secure.lni.wa.gov/verify/Detail.aspx?UBI=<ubi>&LIC=<license, * as %2A>&SAW=`

## Match rate against the official lookup

**Pending a human check.** `scripts/phase0.py` writes `out/phase0_sample.csv` (30 active,
10 suspended, 10 expired) with a lookup link and blank Y/N columns. The file is not
committed because it names real contractors and this repository is public.

One record was compared by script before the Access Agreement was read. License status and
expiry, the current policy and both bonds matched.

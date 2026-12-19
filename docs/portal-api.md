# Brunata Nutzerportal — Reverse-engineered API reference

This document captures what we learned by observing the SAPUI5 frontend at
`https://nutzerportal.brunata-muenchen.de/`. The portal is a SAP NetWeaver
backend with OData v2 services. After login, all data is fetched through
`POST /sap/opu/odata/.../$batch` requests that wrap inner OData GETs in
multipart/mixed envelopes.

Captured 2026-05-12, login flow captured 2026-05-14, against the production
portal.

## Authentication

Login is a **two-step plain-HTTP flow** against `NP_REG_LOGON_SRV_01` — no
browser, no JS. It reproduces exactly what the SAPUI5 "Anmelden" button does
under the hood.

### Step 1 — validate credentials

POST the email + password to `NP_REG_LOGON_SRV_01/CredentialSet` inside a
`$batch` **changeset** (a changeset is required because it's a POST, not a
GET):

```
POST /sap/opu/odata/bme/NP_REG_LOGON_SRV_01/$batch?sap-client=201
Content-Type: multipart/mixed; boundary=batch_...

  --batch_...
  Content-Type: multipart/mixed; boundary=changeset_...

    --changeset_...
    Content-Type: application/http
    Content-Transfer-Encoding: binary

    POST CredentialSet?sap-client=201 HTTP/1.1
    Content-Type: application/json

    {"Action":"validLCR","Email":"<email>","Password":"<base64(plaintext)>"}
    --changeset_...--
  --batch_...--
```

The password is **Base64-encoded plaintext** — no hashing, no salt, no
client-side crypto. The outer `$batch` POST always answers `HTTP 202`; the
real result is the **inner** response:

- **Success** → inner `HTTP/1.1 201 Created`, body
  `{"d":{"Action":"validLCR","Userid":"N00000000000","Serviceurl":"nutzerportal.brunata-muenchen.de/np_dienste",...}}`.
  This step only *validates* — it sets **no** session cookies.
- **Failure** → inner `HTTP/1.1 400` with an OData error envelope,
  `code: /BME/KP_MSG_CORE/008` ("Die Benutzerkennung oder das Kennwort sind
  ungültig.").

### Step 2 — open the session

GET the `Serviceurl` returned by step 1, with HTTP Basic auth using the
**`Userid`** (`N00000000000` — *not* the email) and the plaintext password:

```
GET https://nutzerportal.brunata-muenchen.de/np_dienste
Authorization: Basic base64("<Userid>:<password>")
```

SAP answers this with `Set-Cookie: MYSAPSSO2` (the SSO logon ticket) +
`SAP_SESSIONID_GP1_201` (the session). Those cookies authenticate every
subsequent OData call — the fetcher just keeps reusing the same cookie jar.

An optional `HEAD NP_REG_LOGON_SRV_01/?sap-client=201` before step 1 seeds the
`sap-usercontext` cookie; the SAPUI5 frontend does it, so the fetcher mirrors
it, but the flow works without it.

### CSRF token (data services only)

`$batch` POSTs to the **data** services need an `X-CSRF-Token`, obtained by
`HEAD <service>/?sap-client=201` with header `X-CSRF-Token: Fetch`. The token
comes back in the `X-CSRF-Token` response header and stays valid for the
session. The login `$batch` POST itself does **not** need a CSRF token — it's
the session-creating call.

## SAP context headers — required for `$batch`

Beyond cookies and the CSRF token, every business-data request that goes
through ``$batch`` needs two application-level headers on the **inner**
HTTP request inside the multipart body:

| Header | Value |
|---|---|
| `UserUnitID` | the user's `Nutzein` |
| `ContactPerson` | the user's `Partner` ID |

Without them the SAP gateway throws a generic
``/BME/KP_MSG_CORE/224 — "Oh Nein ... dies hätte nicht passieren dürfen."``
500 error. Both values are sourced from `NP_APPLAUNCHER_SRV/UserContextSet`
on every cold-start.

## Direct GETs vs `$batch`

`NP_APPLAUNCHER_SRV/UserContextSet` accepts a plain HTTP GET. The
data-bearing services (`NP_UVI_SRV`, `NP_DASHBOARD_SRV`) do **not** —
the SAP gateway rejects direct GETs to their entity sets with the same
generic 500, and only the `$batch` POST envelope works. We therefore use
direct GET only for the cold-start UserContextSet discovery, and `$batch`
for everything else.

## User identity

Every data query is keyed by `Nutzein` (the Nutzeinheit / user-unit ID). This
is a numeric string like `'0000000000'`. It can be discovered via:

```
GET /sap/opu/odata/bme/NP_UVI_SRV/DatesSet?$filter=IsCalendar eq true
```

— the response rows all carry the user's `Nutzein`. (The portal also publishes
the same ID through `NP_GENERIC_SRV` and `NP_APPLAUNCHER_SRV` very early in
the load sequence, so any of those work.)

## Services overview

| Service | Purpose |
|---|---|
| `NP_REG_LOGON_SRV_01` | Registration / logon flow |
| `NP_GENERIC_SRV` | Generic helpers (config, language, …) |
| `NP_APPLAUNCHER_SRV` | Navigation menu, available apps |
| `NP_NOTIFICATION_SRV` | Inbox notifications |
| `NP_MEAREA_SRV` | Measurement area metadata |
| `NP_DASHBOARD_SRV` | Übersicht page: YTD totals, YoY, building comparison |
| `NP_UVI_SRV` | Verbrauch page: monthly breakdown, per-room, time selection |

For our purposes only **`NP_DASHBOARD_SRV`** and **`NP_UVI_SRV`** matter.

## Query parameters

These parameters appear in `$filter` clauses on the relevant entity sets.

| Param | Meaning | Values |
|---|---|---|
| `Nutzein` | User unit ID | `'0000000000'` |
| `Bis` | Period end date (inclusive) | `datetime'YYYY-MM-DDT00:00:00'`. YTD uses the last day with data (e.g. `2026-04-30`). Full years use the year-end (`2025-12-31`, `2024-12-31`, …). The dashboard variant shifts to `T22:00:00`; both are accepted. |
| `Kotyp` | Cost type (Kostenart) | `HZ01` Heizung, `KW01` Kaltwasser, `WW01` Warmwasser |
| `InKwh` | "kWh vs. Einheiten" toggle | `true` = values reported in kWh, `false` = values in Verbrauchswerteinheiten ("Einh." = allocator units). Kaltwasser is always `false` because m³ isn't kWh-convertible. |
| `IsWeatherAdjusted` | "Witterungsbereinigt" toggle | `true` / `false`. Only meaningful for Heizung. UVI sends this explicitly; the dashboard omits it (server treats omission as `false`). |
| `KJahr` | "Kalenderjahr" — sent by the frontend for `CumuConsLGCompSet` | No observed effect: for Heizung and Warmwasser, `true`, `false` and omitting it return the same values, and the response always echoes `false`. We keep sending `true`, like the frontend. |

`InKwh=true` is what HA wants. We never expose `InKwh=false` results.

## Entity sets we use

### `NP_UVI_SRV/CumuConsumptionMonSet`

**Per-month** consumption for one cost type over a period. Despite the "Cumu"
in the name, this set is **not cumulative** — each row is one month's value
in the ``Verbrauch`` field. Sum across rows for YTD.

(The Übersicht widget uses ``NP_DASHBOARD_SRV/CumuConsMonCompSet`` instead,
which returns one row per month-end with a cumulative ``Aktuell`` already
joined to last year's ``Vorjahr``. Different entity set, different shape.)

**Filter:** `Nutzein, Bis, Kotyp, InKwh, IsWeatherAdjusted`

**Per-row fields of interest:**

| Field | Meaning |
|---|---|
| `Datum` | Month end (`/Date(ms)/` epoch) |
| `Verbrauch` | Per-month consumption value |
| `Massread` | `KWH` / `MTQ` (m³) / `VBW` (Einheiten) |
| `MassreadTxt` | Display unit string |
| `InKwh` | Echo of the request param |
| `IsWeatherAdjusted` | Echo of the request param |

To get the up-to-date YTD for the period: sum `Verbrauch` over all rows.

### `NP_UVI_SRV/CumuConsumptionRoomSet`

Per-room heating breakdown. **Heizung only** — even if you request it with
`Kotyp='KW01'` (water), the response always contains HZ01 entries.

**Filter:** `Nutzein, Bis` (Kotyp and unit toggles are ignored)

**Per-row fields:**

| Field | Meaning |
|---|---|
| `Raum` | Room code: `BAD`, `ESS`, `KIN`, `KUE`, `SZ`, `WZ` |
| `RaumTxt` | German display name: Bad, Esszimmer, Kinderzimmer, Küche, Schlafzimmer, Wohnzimmer |
| `Anteil` | Percentage of total heating in this room (e.g. `"32.15"`) |
| `Verbrauch` | Absolute consumption — **always in VBW Einheiten**, not kWh |
| `Massread` | `"VBW"` |

To get per-room **kWh**, we don't use `Verbrauch` directly — we compute
`room_kwh = Anteil/100 × heizung_total_kwh` where the total comes from
`CumuConsumptionMonSet` with `InKwh=true`.

### `NP_UVI_SRV/CumuConsLGCompSet`

Building-average comparison (Liegenschaftsvergleich). Values are cumulative
from January 1 through `Bis`.

**Filter:** `Nutzein, Bis, Kotyp, InKwh, KJahr=true`

The response has three rows, told apart by `Vbkz`. Your own value is the
`"I"` row, which has always come first. The `"Y"` and `"Z"` rows look like
helper values for the portal's chart: they can nearly always be derived from
the rounded `Verbrauch` and `LgVerbrauch`, so they add no precision.

**Per-row fields:**

| Field | Meaning |
|---|---|
| `Verbrauch` | Your consumption (in the `"I"` row), normalized — see below |
| `LgVerbrauch` | Building average, same unit; identical in all three rows |
| `MassreadTxt` | Display unit, including the normalization (e.g. `kWh/m²`) |
| `Vbkz` | Row type: `"I"` (you), `"Y"`, `"Z"` |
| `Refnutzer` | National average ("Bundesdurchschnitt" on the Verbrauch page), same unit. Only filled for Heizung and Warmwasser with `InKwh=true` |

Comparison percentage we expose: `your / building × 100`.

We don't use `Refnutzer`. It is a fixed profile: every month-end returned the
same value in 2024, 2025 and 2026 (49 kWh/m² for a full year of Heizung, 10
for Warmwasser), so it reflects neither the building nor the weather. It is
also a year-to-date total in whole numbers, so it has the same precision
problem as the building average.

**Units and precision** (probed 2026-12-19 over all month-ends of 2025).
Unlike `CumuConsumptionMonSet`, the values are normalized, and they arrive
already rounded:

| Cost type | `InKwh` | Unit | Precision |
|---|---|---|---|
| Heizung | `true` | kWh/m² | whole numbers |
| Heizung | `false` | Einh./m² | whole numbers |
| Warmwasser | `true` | kWh/m² | whole numbers |
| Warmwasser | `false` | m³/m² | two decimals, but the values are well below 1 |
| Kaltwasser | `false` | m³/Nutzeinheit | two decimals |

#### Why there is no per-month comparison for Heizung and Warmwasser

A single month's ratio would be the difference between two month-ends,
`(you_m - you_{m-1}) / (building_m - building_{m-1})`. With whole numbers
each difference can be off by almost 1, which is far too much for monthly
values. Made-up example: you go from 50 to 62 and the building from 40 to 48,
so the month reads 12 / 8 = 150%, but the true ratio can be anywhere from
about 120% to 185%. In summer the heating difference is simply 0 / 0.

We found no way to get unrounded values:

- `InKwh=false` only changes the unit; the resolution is barely better.
- `KJahr` has no effect (see [Query parameters](#query-parameters)).
- `NP_DASHBOARD_SRV/CumuConsLGCompSet` returns identical numbers.
- No other entity set in `NP_UVI_SRV` or `NP_DASHBOARD_SRV` has a building
  value, and the portal's own page shows the same whole numbers.
- `$metadata` declares both fields as plain `Edm.String` (`MaxLength=36`),
  with no precision or scale.

Your own monthly consumption is available precisely from
`CumuConsumptionMonSet`, but that doesn't help: the building average is the
rounded side.

Kaltwasser is precise enough, so it gets `kaltwasser_vs_avg_month`, computed
from two consecutive month-ends (January uses its own value, since the totals
restart each year). Two things to know about the responses:

- For the in-progress month, `Bis` = end of the current month returns an
  estimate for both sides, just like `CumuConsumptionMonSet` (`Vbkz='E'`
  there). The comparison set itself has no flag for it.
- Months before the unit had remotely readable meters return an OData error,
  `/BME/NP_UVI/001` ("Ihre Nutzeinheit ist nicht Smart- oder Fernfunkfähig."),
  even though `DatesSet` lists the whole year. The totals start at zero in the
  first month with data. A `Bis` in a year that hasn't started yet returns
  `/BME/NP_UVI/002` instead.

### `NP_DASHBOARD_SRV/CumuConsMonCompSet`

Used by the Übersicht widget — same shape as `CumuConsumptionMonSet` but
returns one row per month-end with the YoY pair already joined. For the
pivoted flow we use the UVI variant instead so we have a single source.

## Time conventions

- All `Bis` / `Datum` request parameters use OData v2 `datetime'YYYY-MM-DDTHH:MM:SS'` literals. The portal accepts both `T00:00:00` and `T22:00:00` for the same logical period.
- Response timestamps come as `/Date(milliseconds_since_epoch)/`. They are UTC instants — the portal sometimes encodes midnight Europe/Berlin as `Date(...22:00 UTC)`, sometimes as `Date(...00:00 UTC)`. Treat the date portion only.

## Per-period boundaries

`DatesSet` (with `$expand=Units` and `$filter=IsCalendar eq true`) returns
one row per available year, each with `Abdatum` (period start) and `Bisdatum`
(period end). For the current year, `Bisdatum` is the last **fully-closed**
month-end (e.g. on 2026-05-12 the portal reports `Bisdatum=2026-04-30`).

Quirks of the data-side `Bis` filter we discovered by probing:

- The response always contains exactly 12 rows (Jan–Dec); `$filter` clauses
  on `Datum` are silently ignored. Selectivity comes only from `Bis`.
- Setting `Bis` to a **future month-end** within the current year unlocks
  the portal's preliminary in-progress-month `Verbrauch` for that month
  (e.g. `Bis=2026-05-31` returns May with a non-null value on May 12).
- Setting `Bis` to a date that is **not a month-end** (e.g. today's date)
  is silently treated like `Bis=<last-completed-month-end>` — no
  preliminary value is returned.

### Bis policy for HA polling

The fetcher uses **end-of-current-month** as `Bis` (e.g. `2026-05-31`) to
include the preliminary in-progress month in the YTD total — this keeps the
HA energy sensor fresh between Brunata's monthly meter reads. Year boundaries
are handled defensively: we never advance `Bis` into a year the portal
doesn't already know about (so on e.g. 2027-01-05 we stay on
`Bis=2026-12-31` until the portal acknowledges 2027).

The unbumped `Bisdatum` from `DatesSet` is still surfaced separately as
`last_update_date` — that is the date HA users see for "when did the portal
last close a month", which only ticks forward when Brunata processes
end-of-month readings.

### How often the preliminary value actually updates

**Irregular and infrequent.** Observed over a longer run: the
preliminary current-month `Verbrauch` (the "Prognose" in the portal UI,
flagged `Vbkz='E'` in the API) can sit unchanged for **several days at
a time** between recomputations. Brunata gives no documented schedule
and the API exposes no "last refreshed" timestamp (see `probe_freshness.py`
findings), so we can't predict when the next jump will land.

Practical consequences:

- The default `scan_interval_hours: 24` is already aggressive; lowering
  it just polls the same number repeatedly. There's no benefit unless
  you want tighter latency on the eventual update.
- A stable value over multiple days is not a sign anything is broken —
  the add-on faithfully publishes whatever the portal returns each
  cycle. Sanity-check against the portal UI's "Prognose" if it ever
  feels wrong.
- The closed-month values (`Vbkz=''`) and `last_update_date` only tick
  when Brunata actually finalises a month, typically a few days into
  the following month.

## Playwright is investigation-only

The production add-on (`server.py` / `_brunata_api.py` / `_brunata_backfill.py`)
talks to the portal entirely over plain HTTP via `httpx` — login included
(see Authentication above). **No browser is installed in the container.**

Playwright lives on purely for **investigation**, and only in the dev
environment (`pip install -r requirements-dev.txt` + `playwright install
chromium`):

- `explore_portal.py` — interactive non-headless browser; logs in, opens
  Verbrauch, lets you click around while a network logger writes
  `portal_network.jsonl` to the system temp dir.
- `probe_login.py` — drives the browser login and records every
  request/response, so you can see what the SAPUI5 "Anmelden" button sends.
  This is how the two-step HTTP login above was reverse-engineered.
- `_brunata_scraper.py` (+ `run_scraper_once.py`) — the legacy DOM-scraping
  code path, kept as a reference fallback.

If the portal ever changes its login or data flow, drive it with the browser
again to see what changed, then port the fix back into the HTTP path. The
SAPUI5 login form selectors, for that investigation:

| Selector | Field |
|---|---|
| `#__component0---Start--idEmailInput-inner` | email |
| `#__component0---Start--idPassword-inner` | password |
| `button:has-text("Anmelden")` | submit |

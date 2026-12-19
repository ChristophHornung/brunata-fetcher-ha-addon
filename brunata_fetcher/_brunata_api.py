#!/usr/bin/env python3
"""Cookie-authed Brunata OData fetcher.

Pure-HTTP path: logs in by POSTing credentials to the
``NP_REG_LOGON_SRV_01/CredentialSet`` ``$batch`` endpoint (the same call
the SAPUI5 "Anmelden" button makes — see ``_login_http``), then reuses
the resulting SAP session cookies for plain OData calls against
``NP_UVI_SRV``. No browser involved. See ``docs/portal-api.md`` for the
reverse-engineered reference of the endpoints used here.

The browser-based ``_login`` (and the ``_SEL_*`` / ``_CHROMIUM_ARGS``
constants) are kept for the investigation scripts — they're plain Python
and don't import Playwright, so they don't drag a browser dependency
into the production import path.

Output on success::

    {
        "status": "ok",
        "data": {
            "last_update_date": "30.04.2026",
            "Heizung": 5681.0,            # kWh
            "Kaltwasser": 28.38,           # m³
            "Warmwasser": 448.0,           # kWh
            "comparison_pct": {            # your / building * 100
                "Heizung": 109.3,
                "Kaltwasser": 109.2,
                "Warmwasser": 90.5
            },
            "comparison_month_pct": {      # same, latest month on its own
                "Kaltwasser": 95.0
            },
            "rooms_kwh": {                 # heating, recalculated to kWh
                "Bad": 329.5,
                ...
            },
            "rooms_pct": {                 # raw Anteil
                "Bad": 5.80,
                ...
            }
        }
    }

Output on error matches the existing scraper contract::

    {"status": "error", "type": "login"|"fetch"|"config", "message": "..."}
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from typing import Any, TypedDict
from urllib.parse import quote


_LOGGER = logging.getLogger("brunata_fetcher.api")


_PORTAL_HOST = "https://nutzerportal.brunata-muenchen.de"
_LOGIN_URL = f"{_PORTAL_HOST}/np_anmeldung/index.html?sap-language=DE"
_UVI_BASE = f"{_PORTAL_HOST}/sap/opu/odata/bme/NP_UVI_SRV"
_APPLAUNCHER_BASE = f"{_PORTAL_HOST}/sap/opu/odata/bme/NP_APPLAUNCHER_SRV"
_LOGON_BASE = f"{_PORTAL_HOST}/sap/opu/odata/bme/NP_REG_LOGON_SRV_01"
_SAP_CLIENT = "201"

# Sent on every httpx request. The portal is a SAP backend that doesn't
# really care about the UA, but matching what the SAPUI5 frontend sends
# keeps our traffic indistinguishable from a real browser session.
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

_SEL_EMAIL = "#__component0---Start--idEmailInput-inner"
_SEL_PASSWORD = "#__component0---Start--idPassword-inner"
_SEL_LOGIN_BUTTON = 'button:has-text("Anmelden")'

# Maps the HA-facing energy-type label to the SAP Kostenart and whether the
# value comes back as kWh. Kaltwasser is always m³ — there is no kWh option.
_ENERGY_TYPE_KOTYP: dict[str, tuple[str, bool]] = {
    "Heizung": ("HZ01", True),
    "Kaltwasser": ("KW01", False),
    "Warmwasser": ("WW01", True),
}

# Cost types whose building comparison is precise enough to difference two
# month-ends into a single month's ratio. The portal rounds Heizung and
# Warmwasser to whole kWh/m2, which makes their monthly differences useless
# (see docs/portal-api.md).
MONTHLY_COMPARISON_TYPES: tuple[str, ...] = ("Kaltwasser",)

# Display names for the room codes the portal returns. Anything outside this
# map is exposed under its raw code so we don't drop unfamiliar rooms.
_ROOM_LABELS: dict[str, str] = {
    "BAD": "Bad",
    "ESS": "Esszimmer",
    "KIN": "Kinderzimmer",
    "KUE": "Küche",
    "SZ": "Schlafzimmer",
    "WZ": "Wohnzimmer",
}


class FetcherConfig(TypedDict, total=False):
    """Config accepted by ``fetch``.

    ``email`` / ``password`` / ``energy_types`` are required at runtime;
    ``http_timeout`` (seconds) is optional.
    """

    email: str
    password: str
    energy_types: list[str]
    http_timeout: float


_REQUIRED_CONFIG_KEYS: tuple[str, ...] = ("email", "password", "energy_types")


# Chromium flags for the browser-based login. The production fetch path no
# longer uses a browser at all (see _login_http), but the investigation
# scripts and the legacy scraper still drive Chromium, and they import this
# list from here. Plain data — no Playwright import.
_CHROMIUM_ARGS: list[str] = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--mute-audio",
    "--disable-breakpad",
    "--disable-extensions",
    "--disable-default-apps",
    "--disable-sync",
    "--disable-component-update",
    "--metrics-recording-only",
    "--no-first-run",
    "--safebrowsing-disable-auto-update",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--password-store=basic",
    "--use-mock-keychain",
    "--disable-features=site-per-process",
    "--disable-blink-features=AutomationControlled",
]


# --- Helpers ----------------------------------------------------------------


def _parse_sap_date(raw: str | None) -> str | None:
    """Convert SAP ``/Date(ms)/`` strings to ISO ``YYYY-MM-DD``.

    Falls back to ``None`` for anything we can't parse. The portal mixes UTC
    midnight and ``T22:00:00`` (midnight Europe/Berlin in UTC), so we always
    extract the date portion of the UTC instant — close enough for our use.
    """
    if not raw:
        return None
    match = re.search(r"/Date\((-?\d+)\)/", raw)
    if not match:
        return None
    ms = int(match.group(1))
    # Bias by 12h so the local date wins regardless of UTC offset encoding
    days = (ms // 1000 + 43200) // 86400
    from datetime import date, timedelta

    return (date(1970, 1, 1) + timedelta(days=days)).isoformat()


def _to_de_date(iso: str | None) -> str | None:
    """Format ``YYYY-MM-DD`` as ``DD.MM.YYYY`` for back-compat MQTT payload."""
    if not iso:
        return None
    try:
        y, m, d = iso.split("-")
        return f"{d}.{m}.{y}"
    except ValueError:
        return None


def _to_float(value: Any) -> float | None:
    """Parse a numeric string from SAP OData, returning ``None`` on failure."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def _odata_filter(parts: list[str]) -> str:
    """Join filter clauses with ``and`` and URL-encode the whole thing."""
    return quote(" and ".join(parts), safe="")


async def _odata_get(client, url: str) -> dict:
    """GET an OData JSON resource and parse it. Raises on non-2xx.

    Note: not all SAP entity sets accept direct GETs; many production OData
    services require the ``$batch`` envelope. Use :func:`_odata_batch_get`
    for those.

    ``client`` is an ``httpx.AsyncClient`` carrying the SAP session cookies.
    """
    response = await client.get(
        url,
        headers={
            "Accept": "application/json",
            "DataServiceVersion": "2.0",
            "MaxDataServiceVersion": "2.0",
        },
    )
    if not response.is_success:
        body_preview = response.text[:300]
        raise RuntimeError(
            f"OData GET failed: status={response.status_code} url={url} "
            f"body={body_preview!r}"
        )
    return response.json()


async def _fetch_csrf_token(client, service_base: str) -> str:
    """Fetch the SAP X-CSRF-Token for a service. Required for ``$batch`` POST."""
    response = await client.request(
        "HEAD",
        f"{service_base}/?sap-client={_SAP_CLIENT}",
        headers={"X-CSRF-Token": "Fetch"},
    )
    if not response.is_success:
        raise RuntimeError(
            f"CSRF token fetch failed: status={response.status_code} "
            f"url={service_base}"
        )
    # httpx headers are case-insensitive.
    token = response.headers.get("x-csrf-token", "")
    if not token or token.lower() == "required":
        raise RuntimeError(f"CSRF token fetch returned {token!r}")
    return token


def _parse_batch_response(text: str) -> list[dict]:
    """Extract JSON payloads from a SAP ``$batch`` ``multipart/mixed`` response.

    Handles both shapes the portal returns:

    * **Flat** — each outer part is a direct ``application/http`` response
      (what the data-path batched GETs produce).
    * **Nested** — each outer part is itself a ``multipart/mixed`` changeset
      wrapping the ``application/http`` response (what a changeset POST,
      e.g. the login ``CredentialSet`` call, produces).

    In both shapes the JSON body sits after the inner ``HTTP/1.1 <status>``
    line and the blank line that ends that response's headers — so we anchor
    on ``HTTP/1.1`` rather than counting blank-line markers.
    """
    # The outer boundary is the first line starting with ``--``.
    outer = ""
    for line in text.split("\r\n"):
        stripped = line.strip()
        if stripped.startswith("--") and stripped != "--":
            outer = stripped.rstrip("-")
            break
    if not outer:
        raise RuntimeError("Could not find outer multipart boundary")

    payloads: list[dict] = []
    for part in text.split(outer):
        # Anchor on the inner HTTP response; the JSON body starts after the
        # blank line that ends that response's headers.
        http_idx = part.find("HTTP/1.1")
        if http_idx < 0:
            continue
        marker = "\r\n\r\n"
        body_start = part.find(marker, http_idx)
        if body_start < 0:
            continue
        body = part[body_start + len(marker) :].strip()
        # Trim any trailing multipart boundary lines after the JSON object.
        last_brace = body.rfind("}")
        if last_brace < 0:
            continue
        body = body[: last_brace + 1]
        if not body.startswith("{"):
            continue
        try:
            payloads.append(json.loads(body))
        except json.JSONDecodeError:
            continue
    return payloads


async def _odata_batch_get(
    client,
    service_base: str,
    inner_gets: list[str],
    *,
    user_unit_id: str | None = None,
    contact_person: str | None = None,
) -> list[dict]:
    """Send a batched GET to a SAP OData v2 service.

    ``client`` is an ``httpx.AsyncClient`` carrying the SAP session cookies.
    ``inner_gets`` is a list of paths relative to the service root (e.g.
    ``CumuConsumptionMonSet?$filter=...``). Returns one parsed JSON payload
    per inner GET, in the same order.

    The multipart body and inner-request headers are matched byte-for-byte
    against what the SAPUI5 frontend produces. SAP NetWeaver's batch parser
    is picky — leading ``\\r\\n``, the extra blank line for the empty GET
    body, and the ``X-Requested-With`` / ``sap-cancel-on-close`` headers all
    matter for the request to be accepted.
    """
    import uuid

    token = await _fetch_csrf_token(client, service_base)
    boundary = "batch_" + uuid.uuid4().hex

    crlf = "\r\n"
    sap_headers: list[str] = []
    if user_unit_id:
        sap_headers.append(f"UserUnitID: {user_unit_id}{crlf}")
    if contact_person:
        sap_headers.append(f"ContactPerson: {contact_person}{crlf}")

    body_parts: list[str] = [crlf]  # frontend prepends one CRLF
    for path in inner_gets:
        body_parts.extend(
            [
                f"--{boundary}{crlf}",
                f"Content-Type: application/http{crlf}",
                f"Content-Transfer-Encoding: binary{crlf}",
                crlf,
                f"GET {path} HTTP/1.1{crlf}",
                f"sap-cancel-on-close: true{crlf}",
                *sap_headers,
                f"sap-contextid-accept: header{crlf}",
                f"Accept: application/json{crlf}",
                f"x-csrf-token: {token}{crlf}",
                f"Accept-Language: de{crlf}",
                f"DataServiceVersion: 2.0{crlf}",
                f"MaxDataServiceVersion: 2.0{crlf}",
                f"X-Requested-With: XMLHttpRequest{crlf}",
                crlf,  # blank line ends inner request headers
                crlf,  # empty GET body
            ]
        )
    body_parts.append(f"--{boundary}--{crlf}")
    body = "".join(body_parts)

    response = await client.post(
        f"{service_base}/$batch?sap-client={_SAP_CLIENT}",
        headers={
            "Content-Type": f"multipart/mixed; boundary={boundary}",
            "X-CSRF-Token": token,
            "Accept": "multipart/mixed",
            "DataServiceVersion": "2.0",
            "MaxDataServiceVersion": "2.0",
            "sap-cancel-on-close": "true",
            "sap-contextid-accept": "header",
            "X-Requested-With": "XMLHttpRequest",
        },
        content=body,
    )
    if not response.is_success:
        body_preview = response.text[:300]
        raise RuntimeError(
            f"$batch POST failed: status={response.status_code} "
            f"body={body_preview!r}"
        )
    text = response.text
    payloads = _parse_batch_response(text)
    if len(payloads) != len(inner_gets):
        _LOGGER.warning(
            "$batch returned %d payloads for %d requests; raw response head: %r",
            len(payloads),
            len(inner_gets),
            text[:800],
        )
    return payloads


def _results(payload: dict) -> list[dict]:
    """Pull the ``d.results`` array out of a SAP OData v2 JSON response."""
    if not isinstance(payload, dict):
        return []
    d = payload.get("d")
    if isinstance(d, dict):
        results = d.get("results")
        if isinstance(results, list):
            return results
        # Single-entity response: ``d`` is the row directly.
        return [d] if "__metadata" in d else []
    return []


# --- OData queries ----------------------------------------------------------


async def _discover_user_context(client) -> tuple[str, str]:
    """Return ``(UserUnitID, Partner)`` from the app-launcher user context.

    SAP's backend uses these two as application-level headers (``UserUnitID``
    and ``ContactPerson``) on every subsequent business request inside a
    ``$batch`` envelope. Without them the data services return a generic
    500.
    """
    url = f"{_APPLAUNCHER_BASE}/UserContextSet?sap-client={_SAP_CLIENT}"
    payload = await _odata_get(client, url)
    rows = _results(payload)
    if not rows:
        raise RuntimeError("UserContextSet returned no rows")
    nutzein = str(rows[0].get("UserUnitID") or "").strip()
    partner = str(rows[0].get("Partner") or "").strip()
    if not nutzein or not partner:
        raise RuntimeError(
            f"UserContextSet missing UserUnitID/Partner: {rows[0]!r}"
        )
    return nutzein, partner


async def _discover_period(
    client, nutzein: str, partner: str
) -> tuple[str, str]:
    """Return ``(query_bis_literal, official_last_update_iso)``.

    The portal's ``DatesSet`` advertises the last *fully closed* month as
    ``Bisdatum`` (e.g. 2026-04-30 on May 12). Querying with that misses
    the in-progress month, so for the actual data fetch we bump ``Bis``
    forward to end-of-current-month — that unlocks the portal's preliminary
    value for the in-progress month.

    The second return value is the **unbumped** Bisdatum — i.e. the last
    fully-confirmed month-end. It's surfaced as the ``last_update_date``
    sensor so HA shows when Brunata last closed a month, not the
    forward-looking query window.
    """
    from datetime import date as _date, timedelta as _timedelta

    filter_qs = _odata_filter(
        [f"Nutzein eq '{nutzein}'", "IsCalendar eq true"]
    )
    inner = (
        f"DatesSet?sap-client={_SAP_CLIENT}"
        f"&$expand=Units"
        f"&$filter={filter_qs}"
    )
    payloads = await _odata_batch_get(
        client,
        _UVI_BASE,
        [inner],
        user_unit_id=nutzein,
        contact_person=partner,
    )
    if not payloads:
        raise RuntimeError("DatesSet $batch returned no payloads")
    rows = _results(payloads[0])
    if not rows:
        raise RuntimeError(f"DatesSet returned no rows; payload={payloads[0]!r}")

    def _abdatum_iso(row: dict) -> str:
        return _parse_sap_date(row.get("Abdatum")) or ""

    latest = max(rows, key=_abdatum_iso)
    official_iso = _parse_sap_date(latest.get("Bisdatum"))
    if not official_iso:
        raise RuntimeError(f"DatesSet row missing Bisdatum: {latest!r}")

    query_iso = official_iso
    today = _date.today()
    if today.year == int(official_iso[:4]):
        if today.month == 12:
            month_end = _date(today.year, 12, 31)
        else:
            month_end = _date(today.year, today.month + 1, 1) - _timedelta(days=1)
        if month_end.isoformat() > query_iso:
            query_iso = month_end.isoformat()
    return f"datetime'{query_iso}T00:00:00'", official_iso


def _build_uvi_inner_get(entity_set: str, filter_clauses: list[str]) -> str:
    """Build the inner path component of a ``$batch`` GET for NP_UVI_SRV."""
    return (
        f"{entity_set}?sap-client={_SAP_CLIENT}"
        f"&$filter={_odata_filter(filter_clauses)}"
    )


def _parse_monthly(payload: dict) -> tuple[float | None, str | None]:
    """Return (sum_of_monthly_verbrauch, latest_row_date_iso).

    ``NP_UVI_SRV/CumuConsumptionMonSet`` despite its name returns *per-month*
    consumption in the ``Verbrauch`` field, not a cumulative ``Aktuell`` like
    the dashboard's CumuConsMonCompSet. Summing the months gives the YTD
    total for the period.
    """
    rows = _results(payload)
    if not rows:
        return None, None

    def _row_date(row: dict) -> str:
        return _parse_sap_date(row.get("Datum")) or ""

    total = 0.0
    latest_date: str = ""
    saw_value = False
    for row in rows:
        value = _to_float(row.get("Verbrauch"))
        if value is None:
            continue
        total += value
        saw_value = True
        row_date = _row_date(row)
        if row_date > latest_date:
            latest_date = row_date
    if not saw_value:
        return None, None
    return round(total, 2), latest_date or None


def _comparison_row(payload: dict) -> tuple[float, float] | None:
    """Return YTD ``(your_consumption, building_average)``, or None."""
    for row in _results(payload):
        you = _to_float(row.get("Verbrauch"))
        them = _to_float(row.get("LgVerbrauch"))
        if you is not None and them is not None:
            return you, them
    return None


def _month_comparison_pct(
    current: tuple[float, float] | None, previous: tuple[float, float] | None
) -> float | None:
    """Return one month's your / building x 100 from two YTD month-end pairs.

    ``previous`` is ``(0.0, 0.0)`` for the first month of a year. None if a
    side is missing or the building average did not grow, e.g. because the
    portal has no value for the in-progress month yet.
    """
    if current is None or previous is None:
        return None
    you = round(current[0] - previous[0], 2)
    them = round(current[1] - previous[1], 2)
    if you < 0 or them <= 0:
        return None
    return round(you / them * 100, 1)


def _previous_month_end(month_end_iso: str) -> str | None:
    """Return the month-end before ``month_end_iso``; None for January."""
    from datetime import date as _date, timedelta as _timedelta

    month_end = _date.fromisoformat(month_end_iso)
    if month_end.month == 1:
        return None
    return (month_end.replace(day=1) - _timedelta(days=1)).isoformat()


def _parse_comparison(payload: dict) -> float | None:
    """Return your-consumption / building-average × 100, or None."""
    for row in _results(payload):
        you = _to_float(row.get("Verbrauch"))
        them = _to_float(row.get("LgVerbrauch"))
        if you is not None and them is not None and them != 0:
            return round(you / them * 100, 1)
    return None


def _parse_rooms(payload: dict) -> list[dict]:
    rooms: list[dict] = []
    for row in _results(payload):
        raum = str(row.get("Raum") or "").strip()
        if not raum:
            continue
        anteil = _to_float(row.get("Anteil"))
        if anteil is None:
            continue
        rooms.append(
            {
                "Raum": raum,
                "RaumTxt": row.get("RaumTxt") or _ROOM_LABELS.get(raum, raum),
                "Anteil": anteil,
            }
        )
    return rooms


# --- Login ------------------------------------------------------------------


async def _login(page, email: str, password: str) -> None:
    _LOGGER.info("Opening login page")
    await page.goto(_LOGIN_URL, wait_until="domcontentloaded")
    # SAPUI5 bootstraps after DOMContentLoaded and re-renders the form a
    # couple of times while data binding settles. Wait for network to go
    # quiet before checking for the email field — without this the
    # subsequent wait_for_selector can time out on slow hardware even
    # though the element is briefly visible, because Playwright's
    # actionability re-check keeps tripping on the re-renders.
    try:
        await page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        _LOGGER.debug("networkidle wait timed out before login", exc_info=True)
    await page.wait_for_selector(_SEL_EMAIL)
    await page.fill(_SEL_EMAIL, email)
    await page.fill(_SEL_PASSWORD, password)
    await page.click(_SEL_LOGIN_BUTTON)
    try:
        await page.wait_for_load_state("domcontentloaded")
    except Exception:
        _LOGGER.debug("Post-login load state wait raised", exc_info=True)
    # Brief settle so SAP can set its session cookies before we hit OData.
    await page.wait_for_timeout(1500)

    current_url = page.url.lower()
    if "anmeldung" in current_url or "login" in current_url:
        body = (await page.text_content("body") or "").lower()
        if any(
            w in body
            for w in ("ungültig", "invalid", "fehler", "error", "incorrect")
        ):
            raise RuntimeError("LOGIN_FAILED")


async def _login_http(client, email: str, password: str) -> None:
    """Log in to the portal over plain HTTP — no browser, no JS.

    Mirrors what the SAPUI5 "Anmelden" button does, in two steps:

    1. POST the credentials to ``NP_REG_LOGON_SRV_01/CredentialSet`` inside
       a ``$batch`` changeset (password is just Base64-encoded plaintext,
       no client-side crypto). This *validates* the email/password and
       returns the SAP ``Userid`` + service URL.
    2. GET the service URL with HTTP Basic auth (``Userid:password``).
       That's the call SAP answers with the ``MYSAPSSO2`` logon ticket +
       ``SAP_SESSIONID`` session cookie — every later OData call on
       ``client`` reuses them.

    Raises ``RuntimeError("LOGIN_FAILED")`` on bad credentials — step 1
    returns an OData error envelope (code ``/BME/KP_MSG_CORE/008``) — or if
    no session cookie ends up set.
    """
    import base64
    import uuid

    # HEAD warms the logon service and seeds the initial SAP cookies; the
    # SAPUI5 frontend does this before the credential POST, so we mirror it.
    # The credential POST itself doesn't carry an X-CSRF-Token (it's the
    # session-creating call), so a failure here isn't fatal.
    try:
        await client.request(
            "HEAD",
            f"{_LOGON_BASE}/?sap-client={_SAP_CLIENT}",
            headers={"X-CSRF-Token": "Fetch"},
        )
    except Exception as ex:  # pragma: no cover - best-effort warmup
        _LOGGER.debug("Logon-service HEAD warmup failed (%s); continuing", ex)

    pw_b64 = base64.b64encode(password.encode("utf-8")).decode("ascii")
    inner_json = json.dumps(
        {"Action": "validLCR", "Email": email, "Password": pw_b64},
        separators=(",", ":"),
    )

    crlf = "\r\n"
    batch_boundary = "batch_" + uuid.uuid4().hex
    changeset_boundary = "changeset_" + uuid.uuid4().hex
    inner_request = "".join(
        [
            f"POST CredentialSet?sap-client={_SAP_CLIENT} HTTP/1.1{crlf}",
            f"X-Requested-With: XMLHttpRequest{crlf}",
            f"sap-contextid-accept: header{crlf}",
            f"Accept: application/json{crlf}",
            f"Accept-Language: de{crlf}",
            f"DataServiceVersion: 2.0{crlf}",
            f"MaxDataServiceVersion: 2.0{crlf}",
            f"Content-Type: application/json{crlf}",
            f"Content-ID: id-{uuid.uuid4().hex}{crlf}",
            f"Content-Length: {len(inner_json.encode('utf-8'))}{crlf}",
            crlf,
            inner_json,
        ]
    )
    body = "".join(
        [
            crlf,  # frontend prepends one CRLF
            f"--{batch_boundary}{crlf}",
            f"Content-Type: multipart/mixed; boundary={changeset_boundary}{crlf}",
            crlf,
            f"--{changeset_boundary}{crlf}",
            f"Content-Type: application/http{crlf}",
            f"Content-Transfer-Encoding: binary{crlf}",
            crlf,
            inner_request,
            crlf,
            f"--{changeset_boundary}--{crlf}",
            crlf,
            f"--{batch_boundary}--{crlf}",
        ]
    )

    response = await client.post(
        f"{_LOGON_BASE}/$batch?sap-client={_SAP_CLIENT}",
        headers={
            "Content-Type": f"multipart/mixed; boundary={batch_boundary}",
            "Accept": "multipart/mixed",
            "X-Requested-With": "XMLHttpRequest",
            "DataServiceVersion": "2.0",
            "MaxDataServiceVersion": "2.0",
        },
        content=body,
    )
    # The outer $batch POST returns HTTP 202 even when the login fails — the
    # real status is in the inner part. A non-2xx outer status is its own
    # kind of failure (service down, etc.).
    if not response.is_success:
        raise RuntimeError(
            f"login $batch POST failed: status={response.status_code}"
        )

    # validLCR *validates* the email/password and, on success, returns the
    # SAP Userid plus the service URL. On bad credentials it returns an
    # OData error envelope (code /BME/KP_MSG_CORE/008) instead.
    userid = ""
    serviceurl = ""
    for payload in _parse_batch_response(response.text):
        if not isinstance(payload, dict):
            continue
        if "error" in payload:
            err = payload.get("error") or {}
            code = err.get("code", "")
            message = err.get("message")
            msg_value = (
                message.get("value", "")
                if isinstance(message, dict)
                else str(message or "")
            )
            _LOGGER.error(
                "Login rejected by portal: code=%s message=%s", code, msg_value
            )
            raise RuntimeError("LOGIN_FAILED")
        d = payload.get("d")
        if isinstance(d, dict) and d.get("Action") == "validLCR":
            userid = str(d.get("Userid") or "").strip()
            serviceurl = str(d.get("Serviceurl") or "").strip()
    if not userid:
        _LOGGER.error("validLCR returned no Userid; treating as login failure")
        raise RuntimeError("LOGIN_FAILED")

    # validLCR only validates — it doesn't open a session. The SAPUI5
    # frontend then GETs the service URL with HTTP Basic auth
    # (Userid:password, *not* the email); that's the call SAP answers with
    # the MYSAPSSO2 logon ticket + SAP_SESSIONID session cookie.
    service_url = serviceurl or "nutzerportal.brunata-muenchen.de/np_dienste"
    if not service_url.startswith("http"):
        service_url = f"https://{service_url}"
    basic = base64.b64encode(
        f"{userid}:{password}".encode("utf-8")
    ).decode("ascii")
    session_response = await client.get(
        service_url, headers={"Authorization": f"Basic {basic}"}
    )
    if not session_response.is_success:
        raise RuntimeError(
            f"session GET failed: status={session_response.status_code}"
        )
    # Belt-and-braces: a successful session GET always sets the SSO ticket.
    if "MYSAPSSO2" not in client.cookies:
        _LOGGER.error(
            "Session GET set no MYSAPSSO2 cookie; treating as login failure"
        )
        raise RuntimeError("LOGIN_FAILED")


# --- Public API -------------------------------------------------------------


async def fetch(config: FetcherConfig) -> dict:
    """End-to-end: HTTP login, fetch OData, return structured result."""
    import httpx

    start = time.monotonic()
    email = config["email"]
    password = config["password"]
    energy_types = config["energy_types"]
    timeout_s = float(config.get("http_timeout", 60))

    masked = f"***{email[-4:]}" if len(email) >= 4 else "***"
    _LOGGER.info("Fetcher entry: user=%s energy_types=%s", masked, energy_types)

    async with httpx.AsyncClient(
        headers={"User-Agent": _USER_AGENT},
        timeout=httpx.Timeout(timeout_s),
        follow_redirects=True,
    ) as client:
        await _login_http(client, email, password)
        _LOGGER.info("Login complete; switching to OData calls")
        result = await _fetch_all(client, energy_types)

    duration = time.monotonic() - start
    _LOGGER.info("Fetcher exit in %.2fs", duration)
    return result


async def _fetch_all(client, energy_types: list[str]) -> dict:
    nutzein, partner = await _discover_user_context(client)
    bis_literal, official_last_update_iso = await _discover_period(
        client, nutzein, partner
    )
    bis_iso = bis_literal.split("'")[1][:10]
    _LOGGER.info(
        "Period: Nutzein=%s Partner=%s query_Bis=%s last_update=%s",
        nutzein,
        partner,
        bis_iso,
        official_last_update_iso,
    )

    # Build all the inner GETs into a single batched call. Order matters —
    # we map indices back to entity types below.
    common = [f"Nutzein eq '{nutzein}'", f"Bis eq {bis_literal}"]
    inner_gets: list[str] = []
    index_map: list[tuple[str, str]] = []  # (kind, energy_type)

    for energy_type in energy_types:
        kotyp_unit = _ENERGY_TYPE_KOTYP.get(energy_type)
        if kotyp_unit is None:
            _LOGGER.warning("Unknown energy type %r; skipping", energy_type)
            continue
        kotyp, in_kwh = kotyp_unit
        in_kwh_lit = "true" if in_kwh else "false"
        inner_gets.append(
            _build_uvi_inner_get(
                "CumuConsumptionMonSet",
                common
                + [
                    f"Kotyp eq '{kotyp}'",
                    f"InKwh eq {in_kwh_lit}",
                    "IsWeatherAdjusted eq false",
                ],
            )
        )
        index_map.append(("monthly", energy_type))
        inner_gets.append(
            _build_uvi_inner_get(
                "CumuConsLGCompSet",
                common
                + [
                    f"Kotyp eq '{kotyp}'",
                    f"InKwh eq {in_kwh_lit}",
                    "KJahr eq true",
                ],
            )
        )
        index_map.append(("comparison", energy_type))
        # The single-month ratio also needs the YTD pair one month earlier.
        previous_bis_iso = _previous_month_end(bis_iso)
        if energy_type in MONTHLY_COMPARISON_TYPES and previous_bis_iso:
            inner_gets.append(
                _build_uvi_inner_get(
                    "CumuConsLGCompSet",
                    [
                        f"Nutzein eq '{nutzein}'",
                        f"Bis eq datetime'{previous_bis_iso}T00:00:00'",
                        f"Kotyp eq '{kotyp}'",
                        f"InKwh eq {in_kwh_lit}",
                        "KJahr eq true",
                    ],
                )
            )
            index_map.append(("comparison_previous", energy_type))

    # Weather-adjusted Heizung — same monthly set, IsWeatherAdjusted=true.
    # We only do it for Heizung since heating is the only cost type where
    # seasonality matters; cold/warm water consumption isn't weather-driven.
    #
    # Important: the WB query MUST use the unbumped Bisdatum (i.e. the last
    # completed month-end as published by DatesSet) — querying with the
    # bumped current-month-end returns 0 rows. The portal only computes
    # weather adjustment over fully-closed months. Consequence: in the
    # in-progress month the WB sensor lags the raw one by up to ~30 days.
    if "Heizung" in energy_types:
        kotyp, in_kwh = _ENERGY_TYPE_KOTYP["Heizung"]
        in_kwh_lit = "true" if in_kwh else "false"
        wb_bis_literal = f"datetime'{official_last_update_iso}T00:00:00'"
        inner_gets.append(
            _build_uvi_inner_get(
                "CumuConsumptionMonSet",
                [
                    f"Nutzein eq '{nutzein}'",
                    f"Bis eq {wb_bis_literal}",
                    f"Kotyp eq '{kotyp}'",
                    f"InKwh eq {in_kwh_lit}",
                    "IsWeatherAdjusted eq true",
                ],
            )
        )
        index_map.append(("monthly_wb", "Heizung"))

    inner_gets.append(_build_uvi_inner_get("CumuConsumptionRoomSet", common))
    index_map.append(("rooms", ""))

    payloads = await _odata_batch_get(
        client,
        _UVI_BASE,
        inner_gets,
        user_unit_id=nutzein,
        contact_person=partner,
    )
    if len(payloads) != len(index_map):
        raise RuntimeError(
            f"$batch returned {len(payloads)} payloads, expected {len(index_map)}"
        )

    out: dict[str, Any] = {
        "last_update_date": _to_de_date(official_last_update_iso),
        "bis_iso": official_last_update_iso,
        "query_bis_iso": bis_iso,
        "comparison_pct": {},
        "comparison_month_pct": {},
    }
    comparison_current: dict[str, tuple[float, float] | None] = {}
    comparison_previous: dict[str, tuple[float, float] | None] = {}
    heating_total_kwh: float | None = None
    heating_wb_total_kwh: float | None = None
    rooms_payload: dict | None = None

    for (kind, energy_type), payload in zip(index_map, payloads):
        if kind == "monthly":
            total, _row_date = _parse_monthly(payload)
            out[energy_type] = total
            if energy_type == "Heizung":
                heating_total_kwh = total
        elif kind == "monthly_wb":
            total, _row_date = _parse_monthly(payload)
            out["Heizung_witterungsbereinigt"] = total
            heating_wb_total_kwh = total
        elif kind == "comparison":
            out["comparison_pct"][energy_type] = _parse_comparison(payload)
            comparison_current[energy_type] = _comparison_row(payload)
        elif kind == "comparison_previous":
            comparison_previous[energy_type] = _comparison_row(payload)
        elif kind == "rooms":
            rooms_payload = payload

    for energy_type in MONTHLY_COMPARISON_TYPES:
        if energy_type not in comparison_current:
            continue
        # No earlier month was queried in January: YTD starts from zero.
        previous = comparison_previous.get(energy_type, (0.0, 0.0))
        out["comparison_month_pct"][energy_type] = _month_comparison_pct(
            comparison_current[energy_type], previous
        )

    rooms_pct: dict[str, float] = {}
    rooms_kwh: dict[str, float] = {}
    rooms_kwh_wb: dict[str, float] = {}
    if rooms_payload is not None:
        for room in _parse_rooms(rooms_payload):
            label = room["RaumTxt"]
            anteil = float(room["Anteil"])
            rooms_pct[label] = round(anteil, 2)
            if heating_total_kwh is not None:
                rooms_kwh[label] = round(anteil / 100 * heating_total_kwh, 1)
            if heating_wb_total_kwh is not None:
                rooms_kwh_wb[label] = round(
                    anteil / 100 * heating_wb_total_kwh, 1
                )
    out["rooms_pct"] = rooms_pct
    out["rooms_kwh"] = rooms_kwh
    out["rooms_kwh_witterungsbereinigt"] = rooms_kwh_wb

    return out


# --- CLI entry point --------------------------------------------------------


def _validate_config(raw: object) -> FetcherConfig:
    if not isinstance(raw, dict):
        raise ValueError("Config must be a JSON object")
    missing = [k for k in _REQUIRED_CONFIG_KEYS if k not in raw]
    if missing:
        raise ValueError(f"Missing required config key(s): {', '.join(missing)}")
    return raw  # type: ignore[return-value]


def main() -> None:
    try:
        raw = json.loads(sys.stdin.read())
    except Exception as ex:
        _LOGGER.exception("Config decode failed")
        print(json.dumps({"status": "error", "type": "config", "message": str(ex)}))
        sys.exit(1)

    try:
        config = _validate_config(raw)
    except ValueError as ex:
        _LOGGER.error("Config validation failed: %s", ex)
        print(json.dumps({"status": "error", "type": "config", "message": str(ex)}))
        sys.exit(1)

    try:
        result = asyncio.run(fetch(config))
        print(json.dumps({"status": "ok", "data": result}))
    except RuntimeError as ex:
        if "LOGIN_FAILED" in str(ex):
            _LOGGER.error("Login failed")
            print(
                json.dumps(
                    {
                        "status": "error",
                        "type": "login",
                        "message": "Login failed: invalid credentials",
                    }
                )
            )
        else:
            _LOGGER.exception("Fetch runtime error")
            print(
                json.dumps({"status": "error", "type": "fetch", "message": str(ex)})
            )
        sys.exit(1)
    except Exception as ex:
        _LOGGER.exception("Unhandled fetcher exception")
        print(json.dumps({"status": "error", "type": "fetch", "message": str(ex)}))
        sys.exit(1)


if __name__ == "__main__":
    main()

"""Brunata Fetcher add-on — main server.

Reads /data/options.json (injected by HAOS supervisor), fetches consumption
data from the Brunata Nutzerportal over plain HTTP, and publishes results as
MQTT Discovery sensors.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
import logging
import os
import re
import sys
import threading
import time
from urllib import error as urlerror
from urllib import request as urlrequest

import paho.mqtt.client as mqtt

from _brunata_api import MONTHLY_COMPARISON_TYPES, fetch as _brunata_fetch
from _brunata_backfill import (
    backfill_comparison_history as _brunata_backfill_comparison,
    backfill_history as _brunata_backfill,
    signal_live_fetch_completed as _signal_live_fetch_completed,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
)
_LOGGER = logging.getLogger("brunata_fetcher")

# --- Brunata portal constants ------------------------------------------------

_ENERGY_TYPES: dict[str, dict] = {
    "Heizung": {
        "unit": "kWh",
        "label": "Heizung in kWh",
        "device_class": "energy",
        "state_class": "total_increasing",
        "suggested_display_precision": 0,
    },
    "Kaltwasser": {
        "unit": "m³",
        "label": "Kaltwasser in m³",
        "device_class": "water",
        "state_class": "total_increasing",
        "suggested_display_precision": 1,
    },
    "Warmwasser": {
        "unit": "kWh",
        "label": "Warmwasser in kWh",
        "device_class": "energy",
        "state_class": "total_increasing",
        "suggested_display_precision": 0,
    },
}

_DEVICE_INFO = {
    "identifiers": ["brunata_fetcher"],
    "name": "BRUdirekt",
    "manufacturer": "BRUNATA-METRONA",
    "model": "Nutzerportal Fetcher",
}

def _slug_for_room(name: str) -> str:
    """Build a stable MQTT-safe slug from a German room name.

    Per-room labels come back from the portal as ``RaumTxt`` (e.g. ``Küche``).
    We ASCII-fold and lowercase so MQTT discovery topics stay stable across
    HA versions.
    """
    folded = (
        name.lower()
        .replace("ü", "ue")
        .replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ß", "ss")
    )
    return re.sub(r"[^a-z0-9]+", "_", folded).strip("_")

_OPTIONS_FILE = "/data/options.json"
_DISCOVERY_NODE = "brunata_fetcher"
_PORTAL_QUERY_PROBLEM_STATE_TOPIC = "brunata_fetcher/binary_sensor/portal_query_problem/state"
_PORTAL_QUERY_PROBLEM_DISCOVERY_TOPIC = (
    "homeassistant/binary_sensor/brunata_fetcher/portal_query_problem/config"
)
_PORTAL_QUERY_ICON_OK = "mdi:check-decagram-outline"
_PORTAL_QUERY_ICON_PROBLEM = "mdi:alert-decagram-outline"
_LEGACY_PORTAL_QUERY_SUCCESS_DISCOVERY_TOPIC = (
    "homeassistant/binary_sensor/brunata_fetcher/last_portal_query_success/config"
)
_LEGACY_PORTAL_QUERY_SUCCESS_STATE_TOPIC = (
    "brunata_fetcher/binary_sensor/last_portal_query_success/state"
)
_PERSISTENT_NOTIFICATION_ID = "brunata_fetcher_portal_query_failed"

_BACKFILL_COMMAND_TOPIC = "brunata_fetcher/cmd/backfill"
_BACKFILL_COMPARISON_COMMAND_TOPIC = "brunata_fetcher/cmd/backfill_comparison"
_COMMAND_TOPICS = (_BACKFILL_COMMAND_TOPIC, _BACKFILL_COMPARISON_COMMAND_TOPIC)

# Per-request HTTP timeout (seconds). Generous because the SAP backend can
# be slow to answer the first call of a cycle on a cold connection, and we'd
# rather wait than fail a fetch/backfill that would otherwise succeed.
_HTTP_TIMEOUT_S = 180


# --- MQTT helpers ------------------------------------------------------------


def _connect_mqtt(host: str, port: int, user: str, password: str) -> mqtt.Client:
    """Connect to MQTT broker and return a started client."""
    _LOGGER.info(
        "MQTT connect start: host=%s port=%s user_set=%s", host, port, bool(user)
    )
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="brunata_fetcher")
    connected = threading.Event()

    def _on_connect(
        _client: mqtt.Client,
        _userdata: object,
        _flags: mqtt.ConnectFlags,
        reason_code: mqtt.ReasonCode,
        _properties: mqtt.Properties | None = None,
    ) -> None:
        if hasattr(reason_code, "is_failure"):
            is_success = not bool(reason_code.is_failure)
        else:
            reason_value = getattr(reason_code, "value", reason_code)
            is_success = reason_value == 0

        if is_success:
            connected.set()
            _LOGGER.info("MQTT broker connection acknowledged")
            # (Re)subscribe on every connect: a clean-session reconnect after
            # a broker restart drops subscriptions.
            _client.subscribe([(topic, 0) for topic in _COMMAND_TOPICS])
            return
        _LOGGER.error("MQTT connect rejected: rc=%s", reason_code)

    client.on_connect = _on_connect
    if user:
        client.username_pw_set(user, password)
    client.connect(host, port, keepalive=60)
    client.loop_start()
    if not connected.wait(timeout=10):
        client.loop_stop()
        raise RuntimeError("MQTT connect timeout waiting for CONNACK")
    _LOGGER.info("MQTT connect done")
    return client


def _publish_mqtt(
    client: mqtt.Client,
    topic: str,
    payload: str,
    *,
    retain: bool = True,
    qos: int = 1,
) -> None:
    """Publish MQTT message and wait for broker acknowledgment."""
    is_connected_fn = getattr(client, "is_connected", None)
    if callable(is_connected_fn) and not is_connected_fn():
        _LOGGER.warning("MQTT publish skipped while disconnected: topic=%s", topic)
        return

    info = client.publish(topic, payload, qos=qos, retain=retain)
    try:
        try:
            info.wait_for_publish(timeout=10)
        except TypeError:
            info.wait_for_publish()
    except RuntimeError as ex:
        _LOGGER.error("MQTT publish runtime failure: topic=%s err=%s", topic, ex)
        return
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        _LOGGER.error(
            "MQTT publish failed: topic=%s rc=%s retain=%s qos=%s",
            topic,
            info.rc,
            retain,
            qos,
        )
        return
    _LOGGER.debug(
        "MQTT publish ack: topic=%s retain=%s qos=%s",
        topic,
        retain,
        qos,
    )


def _discovery_topic(object_id: str) -> str:
    """Build grouped MQTT discovery topic for this add-on."""
    return f"homeassistant/sensor/{_DISCOVERY_NODE}/{object_id}/config"


def _extract_advanced_options(options: dict) -> dict:
    """Extract advanced options with fallback defaults and legacy compatibility."""
    advanced = options.get("advanced")
    if not isinstance(advanced, dict):
        advanced = {}

    # Keep compatibility with older flat option keys if they still exist.
    mqtt_host = advanced.get("mqtt_host") or options.get("mqtt_host")
    mqtt_port = advanced.get("mqtt_port") or options.get("mqtt_port")
    mqtt_user = advanced.get("mqtt_user") or options.get("mqtt_user")
    mqtt_password = advanced.get("mqtt_password") or options.get("mqtt_password")

    return {
        "mqtt_host": mqtt_host,
        "mqtt_port": mqtt_port,
        "mqtt_user": mqtt_user,
        "mqtt_password": mqtt_password,
    }


def _get_supervisor_token() -> str | None:
    """Return supervisor token from environment or s6 container env files."""
    token = os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HASSIO_TOKEN")
    if token:
        return token

    for token_file in (
        "/run/s6/container_environment/SUPERVISOR_TOKEN",
        "/run/s6/container_environment/HASSIO_TOKEN",
    ):
        try:
            with open(token_file, encoding="utf-8") as file_handle:
                token = file_handle.read().strip()
        except OSError:
            continue
        if token:
            _LOGGER.info("Loaded supervisor token from container environment file")
            return token

    return None


def _fetch_supervisor_mqtt_service() -> dict | None:
    """Fetch MQTT service details from Supervisor API if available."""
    token = _get_supervisor_token()
    if not token:
        _LOGGER.info("Supervisor token not available; skipping MQTT service discovery")
        return None

    req = urlrequest.Request(
        "http://supervisor/services/mqtt",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urlrequest.urlopen(req, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urlerror.HTTPError as ex:
        body = ""
        try:
            body = ex.read().decode("utf-8")
        except (OSError, UnicodeDecodeError):  # pragma: no cover - defensive logging only
            body = "<unavailable>"
        _LOGGER.warning(
            "Supervisor MQTT service discovery failed with HTTP %s: %s",
            ex.code,
            body,
        )
        return None
    except (urlerror.URLError, TimeoutError, json.JSONDecodeError) as ex:
        _LOGGER.warning("Supervisor MQTT service discovery failed: %s", ex)
        return None

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        _LOGGER.warning("Supervisor MQTT service response missing data section")
        return None

    _LOGGER.info(
        "Supervisor MQTT service discovered: host=%s port=%s user_set=%s",
        data.get("host"),
        data.get("port"),
        bool(data.get("username") or data.get("user")),
    )
    return data


def _resolve_mqtt_options(advanced: dict) -> dict:
    """Resolve MQTT options with priority: manual > supervisor service > defaults."""
    discovered = _fetch_supervisor_mqtt_service() or {}

    manual_host = (advanced.get("mqtt_host") or "").strip()
    manual_port = advanced.get("mqtt_port")
    manual_user = advanced.get("mqtt_user") or ""
    manual_password = advanced.get("mqtt_password") or ""

    host = manual_host or discovered.get("host") or "core-mosquitto"
    if manual_host:
        # If a manual host is configured, treat port as manual too.
        port_raw = manual_port if manual_port else 1883
    else:
        # Keep service discovery effective when manual host is left empty.
        port_raw = discovered.get("port") or manual_port or 1883
    try:
        port = int(port_raw)
    except (TypeError, ValueError):
        _LOGGER.warning("Invalid MQTT port '%s'; using default 1883", port_raw)
        port = 1883

    user = manual_user or discovered.get("username") or discovered.get("user") or ""
    password = (
        manual_password
        or discovered.get("password")
        or discovered.get("pass")
        or ""
    )

    _LOGGER.info(
        "Resolved MQTT settings: host=%s port=%s user_set=%s",
        host,
        port,
        bool(user),
    )

    return {
        "mqtt_host": host,
        "mqtt_port": port,
        "mqtt_user": user,
        "mqtt_password": password,
    }


def _normalize_energy_types(
    configured: dict[str, bool] | list[str] | str | None,
) -> list[str]:
    """Return known energy types in canonical order without duplicates."""
    if configured is None:
        configured = []

    if isinstance(configured, dict):
        normalized = [
            energy_type
            for energy_type in _ENERGY_TYPES
            if bool(configured.get(energy_type, False))
        ]
        if not normalized:
            return list(_ENERGY_TYPES)
        return normalized

    if isinstance(configured, str):
        configured = [configured]

    selected = set(configured)
    normalized = [
        energy_type for energy_type in _ENERGY_TYPES if energy_type in selected
    ]
    if not normalized:
        return list(_ENERGY_TYPES)
    return normalized


def _clear_removed_energy_type_entities(
    client: mqtt.Client, selected_energy_types: list[str]
) -> None:
    """Remove HA entities for disabled energy types via retained empty payloads.

    Also clears the matching ``<slug>_vs_avg`` comparison entities and the
    ``heizung_wb`` weather-adjusted variant when Heizung itself is disabled.
    """
    disabled = set(_ENERGY_TYPES).difference(selected_energy_types)
    for energy_type in disabled:
        slug = energy_type.lower().replace(" ", "_")
        object_ids = [slug, f"{slug}_vs_avg"]
        if energy_type in MONTHLY_COMPARISON_TYPES:
            object_ids.append(f"{slug}_vs_avg_month")
        if energy_type == "Heizung":
            object_ids.append("heizung_wb")
        for object_id in object_ids:
            _publish_mqtt(client, _discovery_topic(object_id), "")
            _publish_mqtt(client, f"brunata_fetcher/sensor/{object_id}/state", "")
        _LOGGER.info("Removed disabled energy type entity: %s", energy_type)


def _publish_comparison_discovery(client: mqtt.Client, energy_type: str) -> None:
    """Publish discovery config for the building-comparison percentage entities.

    Every type gets the year-to-date ``<slug>_vs_avg``; types in
    ``MONTHLY_COMPARISON_TYPES`` also get the single-month ``_vs_avg_month``.
    """
    slug = energy_type.lower().replace(" ", "_")
    _publish_percentage_discovery(
        client, f"{slug}_vs_avg", f"{energy_type} vs. Gebäude"
    )
    if energy_type in MONTHLY_COMPARISON_TYPES:
        _publish_percentage_discovery(
            client, f"{slug}_vs_avg_month", f"{energy_type} vs. Gebäude (Monat)"
        )


def _publish_percentage_discovery(
    client: mqtt.Client, object_id: str, name: str
) -> None:
    payload = {
        "name": name,
        "unique_id": f"brunata_fetcher_{object_id}",
        "state_topic": f"brunata_fetcher/sensor/{object_id}/state",
        "unit_of_measurement": "%",
        # measurement => HA keeps monthly mean statistics, and the
        # comparison backfill can import history for this entity.
        "state_class": "measurement",
        "icon": "mdi:home-percent",
        "suggested_display_precision": 0,
        "device": _DEVICE_INFO,
    }
    _publish_mqtt(client, _discovery_topic(object_id), json.dumps(payload))


def _room_device_info(room_label: str, slug: str) -> dict:
    """Per-room device dict, linked to the main BRUdirekt device via via_device.

    Modelling each room as its own logical HA device lets the user assign it
    to the matching HA Area and group room-specific entities there. The
    ``via_device`` link keeps them visually nested under BRUdirekt in the
    Devices list.
    """
    return {
        "identifiers": [f"brunata_fetcher_room_{slug}"],
        "name": f"Heizkostenverteiler {room_label}",
        "manufacturer": "BRUNATA-METRONA",
        "model": "Heizkostenverteiler",
        "via_device": "brunata_fetcher",
    }


def _publish_room_discovery(client: mqtt.Client, room_label: str) -> None:
    """Publish discovery config for a per-room heating kWh entity."""
    slug = _slug_for_room(room_label)
    object_id = f"heizung_{slug}"
    payload = {
        "name": "Heizung",
        "unique_id": f"brunata_fetcher_{object_id}",
        "state_topic": f"brunata_fetcher/sensor/{object_id}/state",
        "unit_of_measurement": "kWh",
        "device_class": "energy",
        "state_class": "total_increasing",
        "suggested_display_precision": 0,
        "icon": "mdi:radiator",
        "device": _room_device_info(room_label, slug),
    }
    _publish_mqtt(client, _discovery_topic(object_id), json.dumps(payload))


def _publish_room_wb_discovery(client: mqtt.Client, room_label: str) -> None:
    """Publish discovery for the per-room weather-adjusted Heizung entity."""
    slug = _slug_for_room(room_label)
    object_id = f"heizung_{slug}_wb"
    payload = {
        "name": "Heizung (witterungsbereinigt)",
        "unique_id": f"brunata_fetcher_heizung_{slug}_wb",
        "state_topic": f"brunata_fetcher/sensor/{object_id}/state",
        "unit_of_measurement": "kWh",
        "device_class": "energy",
        "state_class": "total_increasing",
        "suggested_display_precision": 0,
        "icon": "mdi:radiator-disabled",
        "device": _room_device_info(room_label, slug),
    }
    _publish_mqtt(client, _discovery_topic(object_id), json.dumps(payload))


def _publish_discovery(client: mqtt.Client, energy_types: list[str]) -> None:
    """Publish retained MQTT Discovery config messages for all sensors."""
    _LOGGER.info("Discovery publish start: %d energy types", len(energy_types))
    for energy_type in energy_types:
        cfg = _ENERGY_TYPES.get(energy_type)
        if cfg is None:
            _LOGGER.warning("Unknown energy type '%s' — skipping", energy_type)
            continue

        slug = energy_type.lower().replace(" ", "_")
        payload = {
            "name": energy_type,
            "unique_id": f"brunata_fetcher_{slug}",
            "state_topic": f"brunata_fetcher/sensor/{slug}/state",
            "unit_of_measurement": cfg["unit"],
            "device_class": cfg["device_class"],
            "state_class": cfg["state_class"],
            "suggested_display_precision": cfg["suggested_display_precision"],
            "device": _DEVICE_INFO,
        }
        _publish_mqtt(
            client,
            _discovery_topic(slug),
            json.dumps(payload),
        )
        _publish_comparison_discovery(client, energy_type)
        _LOGGER.info("Published discovery config for %s (+ vs_avg)", energy_type)

    # Heating-only: weather-adjusted variant of the main YTD total.
    if "Heizung" in energy_types:
        _publish_mqtt(
            client,
            _discovery_topic("heizung_wb"),
            json.dumps(
                {
                    "name": "Heizung (witterungsbereinigt)",
                    "unique_id": "brunata_fetcher_heizung_wb",
                    "state_topic": "brunata_fetcher/sensor/heizung_wb/state",
                    "unit_of_measurement": "kWh",
                    "device_class": "energy",
                    "state_class": "total_increasing",
                    "suggested_display_precision": 0,
                    "icon": "mdi:radiator-disabled",
                    "device": _DEVICE_INFO,
                }
            ),
        )
        _LOGGER.info("Published discovery config for Heizung (witterungsbereinigt)")

    # Extra sensor: date of last portal update
    _publish_mqtt(
        client,
        _discovery_topic("last_update"),
        json.dumps(
            {
                "name": "Letztes Update",
                "unique_id": "brunata_fetcher_last_update",
                "state_topic": "brunata_fetcher/sensor/last_update/state",
                "icon": "mdi:calendar-check",
                "device": _DEVICE_INFO,
            }
        ),
    )
    _LOGGER.info("Published discovery config for Letztes Update")

    _publish_mqtt(
        client,
        _discovery_topic("last_portal_query"),
        json.dumps(
            {
                "name": "Letzte Portal-Abfrage",
                "unique_id": "brunata_fetcher_last_portal_query",
                "state_topic": "brunata_fetcher/sensor/last_portal_query/state",
                "device_class": "timestamp",
                "icon": "mdi:clock-check-outline",
                "device": _DEVICE_INFO,
            }
        ),
    )
    _LOGGER.info("Published discovery config for Letzte Portal-Abfrage")

    _publish_mqtt(
        client,
        _discovery_topic("next_portal_query"),
        json.dumps(
            {
                "name": "Naechste Portal-Abfrage",
                "unique_id": "brunata_fetcher_next_portal_query",
                "state_topic": "brunata_fetcher/sensor/next_portal_query/state",
                "device_class": "timestamp",
                "icon": "mdi:clock-outline",
                "device": _DEVICE_INFO,
            }
        ),
    )
    _LOGGER.info("Published discovery config for Naechste Portal-Abfrage")

    _publish_portal_query_problem_discovery(client, _PORTAL_QUERY_ICON_OK)

    # Remove legacy success-status entity to avoid duplicate/contradicting entities.
    _publish_mqtt(client, _LEGACY_PORTAL_QUERY_SUCCESS_DISCOVERY_TOPIC, "")
    _publish_mqtt(client, _LEGACY_PORTAL_QUERY_SUCCESS_STATE_TOPIC, "")
    _LOGGER.info("Published discovery config for Portal-Abfrage Problem")
    _LOGGER.info("Discovery publish done")


def _publish_state(
    client: mqtt.Client,
    data: dict,
    energy_types: list[str],
    *,
    rooms_discovered: set[str],
) -> None:
    """Publish current sensor states.

    ``rooms_discovered`` is mutated in place: each room label we see for the
    first time triggers a one-shot discovery publish (for both the raw and
    weather-adjusted Heizung entities). Rooms that vanish from the response
    don't get cleaned up automatically — they go stale in HA.
    """
    _LOGGER.info("State publish start")
    for energy_type in energy_types:
        value = data.get(energy_type)
        if value is None:
            continue
        slug = energy_type.lower().replace(" ", "_")
        _publish_mqtt(client, f"brunata_fetcher/sensor/{slug}/state", str(value))
        _LOGGER.info("State: %s = %s", energy_type, value)

    # Weather-adjusted Heizung total
    wb_total = data.get("Heizung_witterungsbereinigt")
    if wb_total is not None:
        _publish_mqtt(
            client, "brunata_fetcher/sensor/heizung_wb/state", str(wb_total)
        )
        _LOGGER.info("State: Heizung (witterungsbereinigt) = %s", wb_total)

    comparisons = data.get("comparison_pct") or {}
    if isinstance(comparisons, dict):
        for energy_type, pct in comparisons.items():
            if pct is None:
                continue
            slug = energy_type.lower().replace(" ", "_")
            _publish_mqtt(
                client,
                f"brunata_fetcher/sensor/{slug}_vs_avg/state",
                str(pct),
            )
            _LOGGER.info("State: %s vs avg = %s%%", energy_type, pct)

    month_comparisons = data.get("comparison_month_pct") or {}
    if isinstance(month_comparisons, dict):
        for energy_type, pct in month_comparisons.items():
            if pct is None:
                continue
            slug = energy_type.lower().replace(" ", "_")
            _publish_mqtt(
                client,
                f"brunata_fetcher/sensor/{slug}_vs_avg_month/state",
                str(pct),
            )
            _LOGGER.info("State: %s vs avg (month) = %s%%", energy_type, pct)

    rooms_kwh = data.get("rooms_kwh") or {}
    rooms_kwh_wb = data.get("rooms_kwh_witterungsbereinigt") or {}
    if isinstance(rooms_kwh, dict):
        for room_label, kwh in rooms_kwh.items():
            if kwh is None:
                continue
            slug = _slug_for_room(room_label)
            if not slug:
                continue
            if room_label not in rooms_discovered:
                _publish_room_discovery(client, room_label)
                _publish_room_wb_discovery(client, room_label)
                rooms_discovered.add(room_label)
                _LOGGER.info("Discovered new room: %s", room_label)
            _publish_mqtt(
                client,
                f"brunata_fetcher/sensor/heizung_{slug}/state",
                str(kwh),
            )
            _LOGGER.info("State: Heizung %s = %s kWh", room_label, kwh)
            wb_kwh = rooms_kwh_wb.get(room_label)
            if wb_kwh is not None:
                _publish_mqtt(
                    client,
                    f"brunata_fetcher/sensor/heizung_{slug}_wb/state",
                    str(wb_kwh),
                )
                _LOGGER.info(
                    "State: Heizung %s (witterungsbereinigt) = %s kWh",
                    room_label,
                    wb_kwh,
                )

    last_update = data.get("last_update_date")
    if last_update:
        _publish_mqtt(client, "brunata_fetcher/sensor/last_update/state", last_update)
        _LOGGER.info("State: last_update_date = %s", last_update)
    _LOGGER.info("State publish done")


def _publish_schedule_state(
    client: mqtt.Client, last_run: datetime, next_run: datetime
) -> None:
    """Publish timestamps for last and next planned portal query."""
    last_iso = last_run.isoformat()
    next_iso = next_run.isoformat()

    _publish_mqtt(client, "brunata_fetcher/sensor/last_portal_query/state", last_iso)
    _publish_mqtt(client, "brunata_fetcher/sensor/next_portal_query/state", next_iso)
    _LOGGER.info("State: last_portal_query = %s", last_iso)
    _LOGGER.info("State: next_portal_query = %s", next_iso)


def _validate_scrape_result(
    data: dict, selected_energy_types: list[str]
) -> tuple[bool, str]:
    """Validate scrape payload before treating a cycle as successful."""
    if not isinstance(data, dict):
        return False, "result is not a dictionary"

    has_energy_value = any(data.get(energy_type) is not None for energy_type in selected_energy_types)
    if not has_energy_value:
        return False, "no configured energy value present"

    last_update_date = data.get("last_update_date")
    if not isinstance(last_update_date, str) or not last_update_date.strip():
        return False, "last_update_date missing"

    try:
        parsed_date = datetime.strptime(last_update_date.strip(), "%d.%m.%Y").date()
    except ValueError:
        return False, "last_update_date has invalid format (expected DD.MM.YYYY)"

    today = datetime.now(UTC).date()
    if parsed_date > today + timedelta(days=1):
        return False, "last_update_date is implausibly in the future"
    if parsed_date < datetime(2000, 1, 1).date():
        return False, "last_update_date is implausibly old"

    return True, "ok"


def _publish_portal_query_problem_state(client: mqtt.Client, has_problem: bool) -> None:
    """Publish whether the latest portal query has a problem."""
    state = "ON" if has_problem else "OFF"
    _publish_mqtt(client, _PORTAL_QUERY_PROBLEM_STATE_TOPIC, state)
    _LOGGER.info("State: portal_query_problem = %s", state)


def _publish_portal_query_problem_discovery(client: mqtt.Client, icon: str) -> None:
    """Publish discovery payload for the portal query problem entity."""
    _publish_mqtt(
        client,
        _PORTAL_QUERY_PROBLEM_DISCOVERY_TOPIC,
        json.dumps(
            {
                "name": "Portal-Abfrage Problem",
                "unique_id": "brunata_fetcher_portal_query_problem",
                "state_topic": _PORTAL_QUERY_PROBLEM_STATE_TOPIC,
                "device_class": "problem",
                "payload_on": "ON",
                "payload_off": "OFF",
                "icon": icon,
                "device": _DEVICE_INFO,
            }
        ),
    )


def _send_failure_notification() -> bool:
    """Send persistent notification in Home Assistant when portal query fails."""
    token = _get_supervisor_token()
    if not token:
        _LOGGER.warning("Cannot send notification: supervisor token unavailable")
        return False

    payload = {
        "title": "Brunata Fetcher",
        "message": (
            "Die letzte Portal-Abfrage war nicht erfolgreich. "
            "Bitte pruefe die Add-on-Logs."
        ),
        "notification_id": _PERSISTENT_NOTIFICATION_ID,
    }

    request = urlrequest.Request(
        "http://supervisor/core/api/services/persistent_notification/create",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlrequest.urlopen(request, timeout=10) as response:
            response.read()
    except urlerror.HTTPError as ex:
        body = ""
        try:
            body = ex.read().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            body = "<unavailable>"
        _LOGGER.warning(
            "Failed to send persistent notification (HTTP %s): %s", ex.code, body
        )
        return False
    except (urlerror.URLError, TimeoutError) as ex:
        _LOGGER.warning("Failed to send persistent notification: %s", ex)
        return False

    _LOGGER.info("Sent persistent notification for failed portal query")
    return True


# --- Scraper -----------------------------------------------------------------


async def _run_fetch(options: dict) -> dict | None:
    """Build fetcher config from add-on options and call the OData fetcher."""
    start = time.monotonic()
    config = {
        "email": options["email"],
        "password": options["password"],
        "energy_types": _normalize_energy_types(options.get("energy_types")),
        "http_timeout": _HTTP_TIMEOUT_S,
    }
    _LOGGER.info("Fetch run start: energy_types=%s", config["energy_types"])
    try:
        result = await _brunata_fetch(config)
        duration = time.monotonic() - start
        _LOGGER.info("Fetch run succeeded in %.2fs", duration)
        return result
    except RuntimeError as ex:
        duration = time.monotonic() - start
        if "LOGIN_FAILED" in str(ex):
            _LOGGER.error(
                "Login failed after %.2fs — check email and password in add-on options",
                duration,
            )
        else:
            _LOGGER.error("Fetch error after %.2fs: %s", duration, ex)
    except Exception as ex:
        duration = time.monotonic() - start
        _LOGGER.exception(
            "Unexpected error during fetch after %.2fs: %s", duration, ex
        )
    return None


# --- Backfill watcher -------------------------------------------------------


async def _backfill_watcher(
    event: asyncio.Event,
    lock: asyncio.Lock,
    options: dict,
    energy_types: list[str],
) -> None:
    """Run the historical backfill whenever its MQTT command fires."""
    while True:
        await event.wait()
        event.clear()
        token = _get_supervisor_token()
        if not token:
            _LOGGER.error(
                "Backfill requested but SUPERVISOR_TOKEN is unavailable; "
                "cannot call HA recorder.import_statistics. Skipping."
            )
            continue
        async with lock:
            try:
                _LOGGER.info("Backfill: acquired fetch lock, starting")
                await _brunata_backfill(
                    supervisor_token=token,
                    email=options["email"],
                    password=options["password"],
                    energy_types=energy_types,
                    http_timeout=_HTTP_TIMEOUT_S,
                )
                _LOGGER.info("Backfill: complete")
            except Exception:
                _LOGGER.exception("Backfill failed")


async def _comparison_backfill_watcher(
    event: asyncio.Event,
    lock: asyncio.Lock,
    options: dict,
    energy_types: list[str],
) -> None:
    """Run the building-comparison backfill whenever its MQTT command fires."""
    while True:
        await event.wait()
        event.clear()
        token = _get_supervisor_token()
        if not token:
            _LOGGER.error(
                "Comparison backfill requested but SUPERVISOR_TOKEN is "
                "unavailable; skipping."
            )
            continue
        async with lock:
            try:
                await _brunata_backfill_comparison(
                    supervisor_token=token,
                    email=options["email"],
                    password=options["password"],
                    energy_types=energy_types,
                    http_timeout=_HTTP_TIMEOUT_S,
                )
            except Exception:
                _LOGGER.exception("Comparison backfill failed")


# --- Main loop ---------------------------------------------------------------


async def main() -> None:
    """Load options, connect MQTT and run the polling loop."""
    _LOGGER.info("Server startup: loading options from %s", _OPTIONS_FILE)
    with open(_OPTIONS_FILE, encoding="utf-8") as fh:
        options = json.load(fh)
    _LOGGER.info("Options loaded successfully")

    energy_types: list[str] = _normalize_energy_types(options.get("energy_types"))
    scan_interval: int = int(options.get("scan_interval_hours", 24)) * 3600
    advanced = _extract_advanced_options(options)
    mqtt_options = _resolve_mqtt_options(advanced)

    _LOGGER.info(
        "Starting — energy_types=%s, interval=%dh",
        energy_types,
        options.get("scan_interval_hours", 24),
    )

    mqtt_client = _connect_mqtt(
        mqtt_options["mqtt_host"],
        int(mqtt_options["mqtt_port"]),
        mqtt_options["mqtt_user"],
        mqtt_options["mqtt_password"],
    )

    _publish_discovery(mqtt_client, energy_types)
    _clear_removed_energy_type_entities(mqtt_client, energy_types)

    # Serialize live fetches and on-demand backfills so we never hold two
    # portal sessions open at once — politer to the SAP backend, and avoids
    # interleaved logins racing on the shared cookie jar.
    fetch_lock = asyncio.Lock()
    backfill_event = asyncio.Event()
    comparison_backfill_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _on_mqtt_message(
        _client: mqtt.Client, _userdata: object, msg: mqtt.MQTTMessage
    ) -> None:
        if msg.topic == _BACKFILL_COMMAND_TOPIC:
            _LOGGER.info("MQTT backfill command received")
            loop.call_soon_threadsafe(backfill_event.set)
        elif msg.topic == _BACKFILL_COMPARISON_COMMAND_TOPIC:
            _LOGGER.info("MQTT comparison backfill command received")
            loop.call_soon_threadsafe(comparison_backfill_event.set)

    mqtt_client.on_message = _on_mqtt_message
    mqtt_client.subscribe([(topic, 0) for topic in _COMMAND_TOPICS])
    _LOGGER.info("Subscribed to command topics: %s", ", ".join(_COMMAND_TOPICS))

    asyncio.create_task(
        _backfill_watcher(backfill_event, fetch_lock, options, energy_types)
    )
    asyncio.create_task(
        _comparison_backfill_watcher(
            comparison_backfill_event, fetch_lock, options, energy_types
        )
    )

    cycle = 0
    failure_notification_sent = False
    portal_query_problem_icon: str | None = None
    rooms_discovered: set[str] = set()
    while True:
        cycle += 1
        cycle_start = time.monotonic()
        run_started_at = datetime.now(UTC)
        _LOGGER.info("Cycle %d starting fetch", cycle)
        async with fetch_lock:
            data = await _run_fetch(options)
        is_valid_result = False
        if data is not None:
            is_valid_result, invalid_reason = _validate_scrape_result(data, energy_types)
            if not is_valid_result:
                _LOGGER.warning(
                    "Cycle %d fetch result failed validation: %s", cycle, invalid_reason
                )

        if data is not None and is_valid_result:
            _publish_state(
                mqtt_client, data, energy_types, rooms_discovered=rooms_discovered
            )
            _publish_portal_query_problem_state(mqtt_client, False)
            if portal_query_problem_icon != _PORTAL_QUERY_ICON_OK:
                _publish_portal_query_problem_discovery(
                    mqtt_client, _PORTAL_QUERY_ICON_OK
                )
                portal_query_problem_icon = _PORTAL_QUERY_ICON_OK
            failure_notification_sent = False
            # Let a running seam-bridge task know a fresh state just landed,
            # so it can adjust against a short-term row that already carries
            # the latest portal value.
            _signal_live_fetch_completed()
            _LOGGER.info("Cycle %d fetch complete", cycle)
        else:
            _publish_portal_query_problem_state(mqtt_client, True)
            if portal_query_problem_icon != _PORTAL_QUERY_ICON_PROBLEM:
                _publish_portal_query_problem_discovery(
                    mqtt_client, _PORTAL_QUERY_ICON_PROBLEM
                )
                portal_query_problem_icon = _PORTAL_QUERY_ICON_PROBLEM
            if not failure_notification_sent:
                notification_sent = await asyncio.to_thread(_send_failure_notification)
                failure_notification_sent = notification_sent
            _LOGGER.warning(
                "Cycle %d fetch returned no data — will retry after interval", cycle
            )

        cycle_duration = time.monotonic() - cycle_start
        next_run_at = datetime.now(UTC) + timedelta(seconds=scan_interval)
        _publish_schedule_state(mqtt_client, run_started_at, next_run_at)
        _LOGGER.info("Cycle %d finished in %.2fs", cycle, cycle_duration)
        _LOGGER.info("Next fetch in %d seconds", scan_interval)
        await asyncio.sleep(scan_interval)


if __name__ == "__main__":
    asyncio.run(main())

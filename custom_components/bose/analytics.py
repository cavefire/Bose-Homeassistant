"""Opt-in usage statistics for the Bose integration.

One event is sent per speaker when it connects, at most once per Home
Assistant run (reloads, reconnects and IP changes do not send it again):
- ``speaker_added``: the first time a newly added speaker connects.
- ``speaker_connected``: every other first connect after a Home Assistant start.

Only non-identifying product information is sent: productName, productType,
regionCode, softwareVersion, the list of supported API endpoints
(/system/capabilities) and ``speaker_id``, a salted SHA-256 hash of the
speaker GUID. The hash allows counting the same speaker across events without
revealing the GUID.

Never sent: speaker names, serial numbers, raw GUIDs, IP/MAC addresses,
account data or any Home Assistant identifiers. Speakers whose config entry
has not agreed to analytics (setup or Configure → Analytics) send nothing.
"""

from __future__ import annotations

import hashlib
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.loader import async_get_integration

from .const import (
    _LOGGER,
    CONF_ANALYTICS,
    DOMAIN,
    OPENPANEL_API_URL,
    OPENPANEL_CLIENT_ID,
    OPENPANEL_EVENT_SPEAKER_ADDED,
    OPENPANEL_EVENT_SPEAKER_CONNECTED,
)

# Lives in hass.data, so it is reset on every Home Assistant start
_REPORTED_KEY = f"{DOMAIN}_analytics_reported"
_ADDED_REPORTED = "analytics_added_reported"
_GUID_HASH_SALT = "bose-homeassistant-analytics:"
_SYSTEM_INFO_KEYS = ("productName", "productType", "regionCode", "softwareVersion")


def async_setup_analytics(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Send the connect event for a speaker, once per Home Assistant run.

    Must be called at the end of async_setup_entry, once system info and
    capabilities are stored in hass.data.
    """
    reported: set[str] = hass.data.setdefault(_REPORTED_KEY, set())
    if entry.entry_id in reported:
        return
    reported.add(entry.entry_id)

    is_new = not entry.data.get(_ADDED_REPORTED) and hass.is_running
    if not entry.data.get(_ADDED_REPORTED):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, _ADDED_REPORTED: True}
        )

    if (info := _speaker_info(hass, entry)) is None:
        return

    event = OPENPANEL_EVENT_SPEAKER_ADDED if is_new else OPENPANEL_EVENT_SPEAKER_CONNECTED
    hass.async_create_background_task(
        _async_send(hass, event, info), f"bose_analytics_{event}"
    )


def _hash_guid(guid: str) -> str:
    """Return a pseudonymous, stable identifier for a speaker GUID."""
    return hashlib.sha256(f"{_GUID_HASH_SALT}{guid.lower()}".encode()).hexdigest()


def _compact_capabilities(capabilities: dict[str, Any] | None) -> dict[str, str]:
    """Reduce /system/capabilities to {apiGroup: "endpoint,endpoint,..."}.

    OpenPanel flattens nested objects and JSON strings into one property per
    list index; a comma-separated string per group keeps the keys stable
    (capabilities.<apiGroup>) and filterable with "contains".
    """
    result: dict[str, str] = {}
    for group in (capabilities or {}).get("group", []) or []:
        name = group.get("apiGroup", "unknown")
        result[name] = ",".join(
            sorted(
                ep["endpoint"]
                for ep in group.get("endpoints", []) or []
                if "endpoint" in ep
            )
        )
    return result


def _speaker_info(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any] | None:
    """Return the statistics of one speaker, or None if not allowed/available."""
    if not entry.options.get(CONF_ANALYTICS, True):
        return None
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    system_info = data.get("system_info")
    if not system_info:
        return None
    speaker: dict[str, Any] = {}
    if guid := entry.data.get("guid"):
        speaker["speaker_id"] = _hash_guid(guid)
    speaker.update({key: system_info.get(key) for key in _SYSTEM_INFO_KEYS})
    speaker["capabilities"] = _compact_capabilities(data.get("capabilities"))
    return speaker


async def _async_send(hass: HomeAssistant, event: str, speaker: dict[str, Any]) -> None:
    """Send an event for one speaker. Failures are logged at debug level only."""
    integration = await async_get_integration(hass, DOMAIN)
    version = str(integration.version)

    payload = {
        "type": "track",
        "payload": {
            "name": event,
            "profileId": speaker.get("speaker_id"),
            "properties": {"integration_version": version, **speaker},
        },
    }
    headers = {
        "openpanel-client-id": OPENPANEL_CLIENT_ID,
        "User-Agent": f"Bose-Homeassistant/{version}",
        "Origin": "https://github.com/cavefire/Bose-Homeassistant",
    }

    try:
        session = async_get_clientsession(hass)
        async with session.post(
            f"{OPENPANEL_API_URL}/track",
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=15),
            allow_redirects=False,
        ) as resp:
            if resp.status >= 300:
                _LOGGER.debug(
                    "Analytics event %s rejected: HTTP %s %s",
                    event,
                    resp.status,
                    (await resp.text())[:200],
                )
            else:
                _LOGGER.debug(
                    "Analytics event %s sent for speaker_id %s",
                    event,
                    speaker.get("speaker_id"),
                )
    except (aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.debug("Failed to send analytics event %s: %s", event, err)

"""The Bose component."""

import asyncio
import json

from pybose.BoseAuth import BoseAuth, BoseAuthRejectedError
from pybose.BoseResponse import Accessories, NetworkStateEnum
from pybose.BoseSpeaker import BoseRequestException, BoseSpeaker

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv, device_registry as dr

from . import config_flow
from .analytics import async_setup_analytics
from .const import (
    _LOGGER,
    ACCOUNT_REQUIRED_STATUSES,
    CONF_LOCAL_CONTROL,
    CONF_STATIC_TOKEN,
    DOMAIN,
    REQUEST_TIMEOUT,
    TOKEN_REFRESH_DELAY,
    TOKEN_RETRY_DELAY,
)
from .coordinator import BoseCoordinator
from .notice import async_show_notice
from .services import register_speaker_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@callback
def async_migrate_unique_id(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Give entries created before 1.2.3 the unique id newer entries carry.

    Without it Home Assistant cannot tell that the speaker is already set up, so discovery keeps offering it and adding it again creates a duplicate.
    """
    guid = config_entry.data.get("guid")
    if config_entry.unique_id is not None or not guid:
        return

    owner = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, guid)
    if owner is not None and owner.entry_id != config_entry.entry_id:
        _LOGGER.warning(
            "Config entry %s is a duplicate of %s (same speaker %s), remove one of them",
            config_entry.title,
            owner.title,
            guid,
        )
        return

    _LOGGER.info(
        "Adopting %s as unique id of config entry %s", guid, config_entry.title
    )
    hass.config_entries.async_update_entry(config_entry, unique_id=guid)


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Set up Bose integration from a config entry."""
    async_migrate_unique_id(hass, config_entry)
    await async_show_notice(hass)

    hass.data.setdefault(DOMAIN, {})

    # Store device data in a separate dict (instead of modifying config_entry.data)
    hass.data[DOMAIN][config_entry.entry_id] = {
        "config": config_entry.data  # Store configuration data
    }

    if config_entry.data.get(CONF_LOCAL_CONTROL):
        auth = BoseAuth(use_empty_token=True)
    elif config_entry.data.get(CONF_STATIC_TOKEN):
        auth = BoseAuth()
        auth.set_access_token(
            config_entry.data["access_token"], "", config_entry.data["bose_person_id"]
        )
    else:
        auth = await async_setup_auth(hass, config_entry)

    speaker = await connect_to_bose(hass, config_entry, auth)

    if not speaker:
        discovered = await config_flow.Discover_Bose_Devices(hass)
        found = False

        # find the devce with the same GUID
        for device in discovered:
            if device["guid"] == config_entry.data["guid"]:
                _LOGGER.info(
                    "Found device with same GUID, updating IP to: %s", device["ip"]
                )
                hass.config_entries.async_update_entry(
                    config_entry,
                    data={**config_entry.data, "ip": device["ip"]},
                )
                found = True
                break

        if not found:
            raise ConfigEntryNotReady(
                f"Cannot reach the Bose speaker at {config_entry.data['ip']} and it was not discovered under another address"
            )

        new_entry = hass.config_entries.async_get_entry(config_entry.entry_id)
        if new_entry is None:
            _LOGGER.error("Config entry not found after updating IP, aborting setup")
            return False
        config_entry = new_entry
        speaker = await connect_to_bose(hass, config_entry, auth)

    if speaker is None:
        raise ConfigEntryNotReady(
            f"Cannot reach the Bose speaker at {config_entry.data['ip']}"
        )

    try:
        system_info = await speaker.get_system_info()
        capabilities = await speaker.get_capabilities()
        await speaker.subscribe()
    except Exception as err:
        await speaker.disconnect()
        raise ConfigEntryNotReady(
            f"The Bose speaker at {config_entry.data['ip']} did not answer during setup: {err}"
        ) from err

    if not auth.uses_empty_token and not config_entry.data.get(CONF_STATIC_TOKEN):
        # Owned by the entry, so an unload, reload or failed setup cancels it (#125).
        config_entry.async_create_background_task(
            hass, refresh_token_thread(hass, config_entry, auth), "Refresh token"
        )

    # Register device in Home Assistant
    device_registry = dr.async_get(hass)

    identifiers = {(DOMAIN, config_entry.data["guid"])}
    connections = set()

    if speaker.has_capability("/network/status"):
        try:
            network_status = await speaker.get_network_status()
        except BoseRequestException as err:
            # Some speakers refuse this to some accounts ("User not authorized
            # for LAN"). It only provides the MAC address, so carry on without.
            _LOGGER.warning(
                "Cannot read the network status of the Bose speaker at %s, "
                "registering it without its MAC address: %s",
                config_entry.data["ip"],
                err,
            )
            network_status = {}

        primary_name = network_status.get("primary")
        for interface in network_status.get("interfaces", []):
            if (
                interface.get("type") == primary_name
                and interface.get("state", NetworkStateEnum.DOWN) == NetworkStateEnum.UP
            ):
                mac_address = interface.get("macAddress", "")
                if mac_address:
                    formatted_mac = dr.format_mac(mac_address)
                    connections.add((dr.CONNECTION_NETWORK_MAC, formatted_mac))
                break

    speaker_device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers=identifiers,
        connections=connections,
        manufacturer="Bose",
        name=system_info["name"],
        model=system_info["productName"],
        serial_number=system_info["serialNumber"],
        sw_version=system_info["softwareVersion"],
    )

    # Store the speaker object separately
    hass.data[DOMAIN][config_entry.entry_id]["speaker"] = speaker
    hass.data[DOMAIN][config_entry.entry_id]["system_info"] = system_info
    hass.data[DOMAIN][config_entry.entry_id]["capabilities"] = capabilities
    hass.data[DOMAIN][config_entry.entry_id]["auth"] = auth

    coordinator = BoseCoordinator(
        hass,
        speaker,
        config_entry.data["guid"],
    )
    hass.data[DOMAIN][config_entry.entry_id]["coordinator"] = coordinator
    await coordinator.async_config_entry_first_refresh()

    try:
        # Not all Devices have accessories like "Bose Portable Smart Speaker"
        accessories = await speaker.get_accessories()
        await registerAccessories(hass, config_entry, accessories, speaker_device.id)
    except Exception:  # noqa: BLE001
        accessories = []
    hass.data[DOMAIN][config_entry.entry_id]["accessories"] = accessories

    config_entry.async_create_background_task(
        hass,
        reconnection_monitor(hass, config_entry, auth),
        "Bose reconnection monitor",
    )

    # Forward to media player platform
    await hass.config_entries.async_forward_entry_setups(
        config_entry,
        [
            "media_player",
            "select",
            "number",
            "sensor",
            "binary_sensor",
            "switch",
            "button",
            "update",
        ],
    )

    async_setup_analytics(hass, config_entry)

    return True


async def async_setup_auth(hass: HomeAssistant, config_entry: ConfigEntry) -> BoseAuth:
    """Return a BoseAuth holding the entry's valid cloud token."""
    auth = BoseAuth()

    if (
        config_entry.data.get("access_token") is not None
        and config_entry.data.get("refresh_token") is not None
        and config_entry.data.get("bose_person_id") is not None
        and config_entry.data.get("azure_refresh_token") is not None
    ):
        _LOGGER.debug("Using existing access token for %s", config_entry.data["mail"])
        auth.set_access_token(
            config_entry.data["access_token"],
            config_entry.data["refresh_token"],
            config_entry.data["bose_person_id"],
        )
        auth.set_azure_refresh_token(config_entry.data["azure_refresh_token"])

        if not auth.is_token_valid():
            _LOGGER.info(
                "Access token for %s has expired, refreshing it",
                config_entry.data["mail"],
            )
            if not await refresh_token(hass, config_entry, auth):
                raise ConfigEntryNotReady(
                    f"Could not refresh the expired access token for {config_entry.data['mail']}"
                )
    else:
        _LOGGER.warning(
            "Missing authentication tokens for %s, triggering reauthentication",
            config_entry.data.get("mail"),
        )
        raise ConfigEntryAuthFailed(
            f"Authentication required for {config_entry.data.get('mail')}"
        )

    return auth


async def refresh_token_thread(
    hass: HomeAssistant, config_entry: ConfigEntry, auth: BoseAuth
):
    """Refresh the token periodically."""
    while True:
        if (
            auth.get_token_validity_time() > 2 * TOKEN_REFRESH_DELAY
        ):  # when token is valid for more than 2 * refresh-delay ...
            _LOGGER.debug(
                "Token still valid, checking again in %s seconds", TOKEN_REFRESH_DELAY
            )  # wait for 1 x refresh-delay before checking again
            await asyncio.sleep(TOKEN_REFRESH_DELAY)
            continue
        _LOGGER.info("Refreshing token for %s", config_entry.data["mail"])
        try:
            if not await refresh_token(hass, config_entry, auth):
                _LOGGER.error(
                    "Failed to refresh token for %s. Trying again in %s seconds",
                    config_entry.data["mail"],
                    TOKEN_RETRY_DELAY,
                )
            else:
                _LOGGER.info(
                    "Token refreshed successfully for %s. New token valid for %s seconds",
                    config_entry.data["mail"],
                    auth.get_token_validity_time(),
                )
        except ConfigEntryAuthFailed:
            # Token refresh failed due to authentication issue - trigger reauth flow
            _LOGGER.warning(
                "Authentication failed for %s, starting reauthentication flow",
                config_entry.data["mail"],
            )
            hass.async_create_task(
                hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={"source": "reauth", "entry_id": config_entry.entry_id},
                    data=config_entry.data,
                )
            )
            # Stop the refresh loop after triggering reauth
            break
        await asyncio.sleep(TOKEN_RETRY_DELAY)


async def refresh_token(hass: HomeAssistant, config_entry: ConfigEntry, auth: BoseAuth):
    """Refresh the token."""
    try:
        new_token = await hass.async_add_executor_job(auth.do_token_refresh)
        if new_token:
            # Get the updated Azure refresh token from auth object
            azure_refresh_token = auth.get_azure_refresh_token()

            update_data = {
                **config_entry.data,
                "access_token": new_token["access_token"],
                "refresh_token": new_token["refresh_token"],
            }

            # Update Azure refresh token if available
            if azure_refresh_token:
                update_data["azure_refresh_token"] = azure_refresh_token

            hass.config_entries.async_update_entry(
                config_entry,
                data=update_data,
            )
            _LOGGER.info(
                "Token is valid for %s seconds", auth.get_token_validity_time()
            )
            return True
    except BoseAuthRejectedError as e:
        _LOGGER.warning(
            "Refresh token invalid for %s, triggering reauthentication flow: %s",
            config_entry.data["mail"],
            e,
        )
        raise ConfigEntryAuthFailed(
            f"Refresh token invalid for {config_entry.data['mail']}"
        ) from e
    except Exception as e:  # noqa: BLE001
        # Bose unreachable or failing; the caller retries later.
        _LOGGER.error(
            "Failed to refresh token for %s: %s", config_entry.data["mail"], e
        )
    return False


async def reconnection_monitor(
    hass: HomeAssistant, config_entry: ConfigEntry, auth: BoseAuth
):
    """Monitor speaker connection and attempt reconnection via mDNS if offline."""
    CHECK_INTERVAL = 30
    RECONNECT_DELAY = 10

    while True:
        await asyncio.sleep(CHECK_INTERVAL)

        if not hass.config_entries.async_get_entry(config_entry.entry_id):
            _LOGGER.debug("Config entry removed, stopping reconnection monitor")
            break

        speaker = hass.data[DOMAIN].get(config_entry.entry_id, {}).get("speaker")
        if not speaker:
            _LOGGER.debug("Speaker object not found, stopping reconnection monitor")
            break

        if not speaker.is_connected():
            _LOGGER.warning(
                "Speaker %s is disconnected, attempting reconnection via mDNS discovery",
                config_entry.data.get("guid"),
            )

            await asyncio.sleep(RECONNECT_DELAY)

            try:
                discovered = await config_flow.Discover_Bose_Devices(hass)
                # mDNS does not always cross between the speaker's network and
                # Home Assistant's (VLANs), so also try the address we have (#125).
                if not any(d["guid"] == config_entry.data["guid"] for d in discovered):
                    discovered.append(
                        {
                            "ip": config_entry.data["ip"],
                            "guid": config_entry.data["guid"],
                        }
                    )
                found = False

                for device in discovered:
                    if device["guid"] == config_entry.data["guid"]:
                        current_ip = config_entry.data.get("ip")
                        new_ip = device["ip"]

                        if current_ip != new_ip:
                            _LOGGER.info(
                                "Device %s found with new IP %s (was %s), updating configuration",
                                config_entry.data["guid"],
                                new_ip,
                                current_ip,
                            )
                            hass.config_entries.async_update_entry(
                                config_entry,
                                data={**config_entry.data, "ip": new_ip},
                            )
                        else:
                            _LOGGER.info(
                                "Device %s found at same IP %s, attempting reconnection",
                                config_entry.data["guid"],
                                current_ip,
                            )

                        new_speaker = await connect_to_bose(
                            hass,
                            hass.config_entries.async_get_entry(config_entry.entry_id)
                            or config_entry,
                            auth,
                        )

                        if new_speaker:
                            try:
                                await speaker.disconnect()
                            except Exception:  # noqa: BLE001
                                pass

                            hass.data[DOMAIN][config_entry.entry_id]["speaker"] = (
                                new_speaker
                            )
                            coordinator = hass.data[DOMAIN][config_entry.entry_id].get(
                                "coordinator"
                            )
                            if coordinator:
                                coordinator.speaker = new_speaker
                                new_speaker.attach_receiver(
                                    coordinator._cache_message  # noqa: SLF001
                                )

                            await new_speaker.subscribe()

                            _LOGGER.info(
                                "Successfully reconnected to device %s at %s",
                                config_entry.data["guid"],
                                device["ip"],
                            )
                            found = True
                        break

                if not found:
                    _LOGGER.warning(
                        "Device %s not found via mDNS discovery, will retry",
                        config_entry.data["guid"],
                    )

            except ConfigEntryAuthFailed:
                config_entry.async_start_reauth(hass)
                break
            except Exception:  # noqa: BLE001
                _LOGGER.exception(
                    "Error during reconnection attempt for %s",
                    config_entry.data["guid"],
                )


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    # Disconnect from the speaker
    speaker: BoseSpeaker = hass.data[DOMAIN][config_entry.entry_id].get("speaker")
    if speaker:
        await speaker.disconnect()

    # Remove our stored data
    hass.data[DOMAIN].pop(config_entry.entry_id, None)

    # Unload each platform we originally set up
    platforms = [
        "media_player",
        "select",
        "number",
        "sensor",
        "binary_sensor",
        "switch",
        "button",
        "update",
    ]
    unload_ok = True
    for platform in platforms:
        ok = await hass.config_entries.async_forward_entry_unload(
            config_entry, platform
        )
        unload_ok = unload_ok and ok

    return unload_ok


def setup(hass: HomeAssistant, config: ConfigEntry) -> bool:
    """Set up the Bose component."""

    async def handle_custom_request(call: ServiceCall) -> ServiceResponse:
        raw_device_id = call.data.get("device_id")
        _LOGGER.debug(
            "send_custom_request: device_id=%r (type=%s), all data keys=%s",
            raw_device_id,
            type(raw_device_id).__name__,
            list(call.data.keys()),
        )
        if not raw_device_id:
            raise ValueError("No valid target device provided.")

        if isinstance(raw_device_id, list):
            ha_device_id = raw_device_id[0]
        else:
            ha_device_id = str(raw_device_id)

        resource = call.data["resource"]
        method = call.data["method"]
        body = call.data.get("body", {})

        device_registry = dr.async_get(hass)
        device_entry = device_registry.async_get(ha_device_id)
        if device_entry is None or device_entry.primary_config_entry is None:
            raise ValueError(
                f"No valid config entry found for Home Assistant device_id: {ha_device_id}"
            )
        speaker = hass.data[DOMAIN][device_entry.primary_config_entry]["speaker"]

        if not speaker:
            raise ValueError(
                f"No speaker found for Home Assistant device_id: {ha_device_id}"
            )

        try:
            response = await speaker._request(resource, method, body)  # noqa: SLF001
            return {
                "summary": "Successfully sent request to Bose speaker",
                "description": json.dumps(response, indent=2),
            }
        except Exception as e:  # noqa: BLE001
            return {
                "summary": "Failed to send request to Bose speaker",
                "description": str(e),
            }

    def speaker_for_call(call: ServiceCall) -> BoseSpeaker:
        """Return the speaker of the Bose device a service call targets."""
        ha_device_id = call.data["device_id"]

        device_registry = dr.async_get(hass)
        device_entry = device_registry.async_get(ha_device_id)
        if device_entry is None or device_entry.primary_config_entry is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="config_entry_not_found",
                translation_placeholders={"device_id": ha_device_id},
            )
        speaker = hass.data[DOMAIN][device_entry.primary_config_entry]["speaker"]

        if not speaker:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="speaker_not_found",
                translation_placeholders={"device_id": ha_device_id},
            )
        return speaker

    async def handle_connect_bluetooth_device(call: ServiceCall) -> None:
        """Connect a paired Bluetooth device, which makes it the source."""
        await speaker_for_call(call).connect_bluetooth_sink_device(
            call.data["mac_address"]
        )

    async def handle_disconnect_bluetooth_device(call: ServiceCall) -> None:
        """Disconnect a Bluetooth device."""
        await speaker_for_call(call).disconnect_bluetooth_sink_device(
            call.data["mac_address"]
        )

    async def handle_remove_bluetooth_device(call: ServiceCall) -> None:
        """Remove a paired Bluetooth device."""
        await speaker_for_call(call).remove_bluetooth_sink_device(
            call.data["mac_address"]
        )

    async def handle_set_bluetooth_pairable(call: ServiceCall) -> None:
        """Put the speaker into Bluetooth pairing mode."""
        await speaker_for_call(call).set_bluetooth_sink_pairable()

    for service, handler in (
        ("connect_bluetooth_device", handle_connect_bluetooth_device),
        ("disconnect_bluetooth_device", handle_disconnect_bluetooth_device),
        ("remove_bluetooth_device", handle_remove_bluetooth_device),
        ("set_bluetooth_pairable", handle_set_bluetooth_pairable),
    ):
        hass.services.register(DOMAIN, service, handler)
    hass.services.register(
        DOMAIN,
        "send_custom_request",
        handle_custom_request,
        supports_response=SupportsResponse.ONLY,
    )
    register_speaker_services(hass, speaker_for_call)
    return True


async def registerAccessories(
    hass: HomeAssistant,
    config_entry,
    accessories: Accessories,
    speaker_device_id: str,
):
    """Register accessories in Home Assistant, linked to the speaker's device."""
    device_registry = dr.async_get(hass)

    subs = accessories.get("subs") or []
    rears_raw = accessories.get("rears") or []

    rears: list = []
    if isinstance(rears_raw, dict):
        for v in rears_raw.values():
            if isinstance(v, list):
                rears.extend(v)
            else:
                rears.append(v)
    elif isinstance(rears_raw, list):
        rears = list(rears_raw)
    else:
        rears = [rears_raw]

    # Linked with async_update_device: the via_device parameter of
    # async_get_or_create is deprecated, and its via_device_id replacement
    # only exists since Home Assistant 2026.8.
    for accessory in list(subs) + rears:
        device = device_registry.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={(DOMAIN, accessory.get("serialnum", "N/A"))},
            serial_number=accessory.get("serialnum", "N/A"),
            manufacturer="Bose",
            name=accessory.get("type", "").replace("_", " "),
            model=accessory.get("type", "").replace("_", " "),
            sw_version=accessory.get("version", "N/A"),
        )
        if device.via_device_id != speaker_device_id:
            device_registry.async_update_device(
                device.id, via_device_id=speaker_device_id
            )


async def connect_to_bose(
    hass: HomeAssistant, config_entry: ConfigEntry, auth: BoseAuth
):
    """Connect to the Bose speaker."""
    data = config_entry.data

    speaker = BoseSpeaker(
        host=data["ip"], bose_auth=auth, request_timeout=REQUEST_TIMEOUT
    )

    try:
        await speaker.connect()
    except Exception as e:  # noqa: BLE001
        _LOGGER.error("Failed to connect to Bose speaker (IP: %s): %s", data["ip"], e)
        # connect() opens the websocket and starts its receiver before it reads
        # the capabilities, so a failure after that leaves both running (#125).
        try:
            async with asyncio.timeout(5):
                await speaker.disconnect()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not close the failed connection to %s", data["ip"])
        if (
            data.get(CONF_STATIC_TOKEN)
            and isinstance(e, BoseRequestException)
            and e.http_status in ACCOUNT_REQUIRED_STATUSES
        ):
            _LOGGER.error(
                "The Bose speaker at %s rejected the static token. Check that its clock is within the token's validity",
                data["ip"],
            )
        if (
            auth.uses_empty_token
            and isinstance(e, BoseRequestException)
            and e.http_status in ACCOUNT_REQUIRED_STATUSES
        ):
            raise ConfigEntryAuthFailed(
                f"The Bose speaker at {data['ip']} no longer accepts control without a Bose account"
            ) from e
        return None

    return speaker

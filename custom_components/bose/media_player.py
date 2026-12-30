"""Support for Bose media player."""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

from pybose.BoseResponse import (
    AudioVolume,
    BluetoothSinkList,
    BluetoothSinkStatus,
    BluetoothSourceStatus,
    ContentNowPlaying,
    SystemInfo,
)
from pybose.BoseSpeaker import (
    BoseFunctionNotSupportedException,
    BoseRequestException,
    BoseSpeaker,
)
import pychromecast
from pychromecast import discovery
from pychromecast.discovery import CastBrowser, SimpleCastListener

from homeassistant.components import media_source, zeroconf
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    async_process_play_media_url,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
import homeassistant.helpers.entity_registry as er
from homeassistant.util import dt as dt_util

from .const import (
    _LOGGER,
    CONF_CHROMECAST_AUTO_ENABLE,
    DOMAIN,
    SIGNAL_OPTIONS_UPDATED,
)
from .coordinator import BoseCoordinator
from .entity import BoseBaseEntity

AUDIO_FORMAT_RESOURCE = "/audio/format"
GROUPING_RESOURCE = "/grouping/activeGroups"


@contextmanager
def _grouping_errors() -> Iterator[None]:
    """Show a refused group change to the user instead of a traceback."""
    try:
        yield
    except BoseRequestException as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="grouping_failed",
            translation_placeholders={"error": err.message},
        ) from err


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Bose media player."""
    speaker = hass.data[DOMAIN][config_entry.entry_id]["speaker"]
    system_info = hass.data[DOMAIN][config_entry.entry_id]["system_info"]
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]

    async_add_entities(
        [BoseMediaPlayer(speaker, system_info, hass, coordinator, config_entry)],
        update_before_add=False,
    )


class BoseMediaPlayer(BoseBaseEntity, MediaPlayerEntity):
    """Representation of a Bose speaker as a media player."""

    # The entity of the group's master, None if it is not set up in Home Assistant.
    _group_master: str | None = None

    def __init__(
        self,
        speaker: BoseSpeaker,
        system_info: SystemInfo,
        hass: HomeAssistant,
        coordinator: BoseCoordinator,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the Bose media player."""
        BoseBaseEntity.__init__(self, speaker)
        self.speaker = speaker
        self.coordinator = coordinator
        self.hass = hass
        self._device_id = speaker.get_device_id()
        self._is_on = False
        self._attr_state = MediaPlayerState.OFF
        self._attr_volume_level = 0.5
        self._attr_is_volume_muted = False
        self._attr_source = None
        self._attr_media_image_url = None
        self._attr_media_title = None
        self._attr_media_artist = None
        self._attr_media_album_name = None
        self._attr_media_duration = None
        self._attr_media_position = None
        self._attr_media_position_updated_at = None
        self._now_playing_result = ContentNowPlaying({})
        self._audio_codec = None

        self._attr_group_members = []
        self._attr_source_list: list[str] = []
        self._active_group_id = None
        self._attr_translation_key = "media_player"
        self._cf_unique_id = system_info["name"]
        self._available_sources: dict[str, dict] = {
            "Optical": {"source": "PRODUCT", "sourceAccount": "AUX_DIGITAL"},
            "Cinch": {"source": "PRODUCT", "sourceAccount": "AUX_ANALOG"},
            "TV": {"source": "PRODUCT", "sourceAccount": "TV"},
            "AUX": {"source": "PRODUCT", "sourceAccount": "AUX"},
        }
        self._bluetooth_devices: dict[str, dict] = {}
        self._chromecast_device = None
        self._media_controller = None
        self._speaker_ip = config_entry.data.get("ip")
        self._linked_media_players: dict[str, str] = {}
        self._source_renames: dict[str, str] = {}
        self._config_entry = config_entry

        hass.async_create_task(self.async_update())

        if "media_entities" not in hass.data[DOMAIN]:
            hass.data[DOMAIN]["media_entities"] = {}
        hass.data[DOMAIN]["media_entities"][system_info.get("guid")] = self

        hass.async_create_task(self._async_setup_chromecast())

        self._load_linked_media_players()

        self._setup_linked_player_listeners()

    async def async_added_to_hass(self) -> None:
        """Follow option changes made in the options flow."""
        await super().async_added_to_hass()
        # Not an update listener: those also fire for every token refresh, and
        # Home Assistant only allows them for scheduling a reload.
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_OPTIONS_UPDATED.format(self._config_entry.entry_id),
                self._async_options_updated,
            )
        )

    def _load_linked_media_players(self) -> None:
        """Load linked media players and source renames from config entry options."""
        options = self._config_entry.options
        self._linked_media_players = {}
        self._source_renames = {}

        for key, value in options.items():
            if key.startswith("rename_") and value:
                source_name = key.replace("rename_", "").replace("_", " ")
                for available_source in self._available_sources:
                    if (
                        available_source.replace(" ", "_").replace(":", "_").lower()
                        == source_name.lower()
                    ):
                        if value != available_source:
                            self._source_renames[available_source] = value
                        break

            elif key.startswith("linked_player_") and value:
                source_name = key.replace("linked_player_", "").replace("_", " ")
                for available_source in self._available_sources:
                    if (
                        available_source.replace(" ", "_").replace(":", "_").lower()
                        == source_name.lower()
                    ):
                        self._linked_media_players[available_source] = value
                        break

        _LOGGER.debug("Loaded linked media players: %s", self._linked_media_players)
        _LOGGER.debug("Loaded source renames: %s", self._source_renames)

    def _get_source_display_name(self, source: str) -> str:
        """Get display name for a source (renamed if configured, otherwise original)."""
        return self._source_renames.get(source, source)

    def get_original_sources(self) -> list[str]:
        """Get list of original source names (without renames)."""
        return list(self._attr_source_list)

    def _setup_linked_player_listeners(self) -> None:
        """Setup state change listeners for linked media players."""
        from homeassistant.core import callback
        from homeassistant.helpers.event import async_track_state_change_event

        @callback
        def _linked_player_state_changed(event):
            """Handle state change of linked media player."""
            entity_id = event.data.get("entity_id")
            if entity_id in self._linked_media_players.values():
                for source, linked_entity in self._linked_media_players.items():
                    if linked_entity == entity_id and self._attr_source == source:
                        self._update_from_linked_media_player(entity_id)
                        self.async_write_ha_state()
                        break

        if self._linked_media_players:
            self._config_entry.async_on_unload(
                async_track_state_change_event(
                    self.hass,
                    list(self._linked_media_players.values()),
                    _linked_player_state_changed,
                )
            )

    async def _async_options_updated(self) -> None:
        """Handle options update."""
        self._load_linked_media_players()
        self._setup_linked_player_listeners()
        try:
            await self.async_update()
        except Exception:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to refresh %s after a config entry update",
                self.entity_id,
                exc_info=True,
            )
        self.async_write_ha_state()

    def _update_from_linked_media_player(self, entity_id: str) -> None:
        """Update playback information from a linked media player."""
        try:
            linked_state = self.hass.states.get(entity_id)
            if linked_state is None:
                _LOGGER.debug("Linked media player %s not found", entity_id)
                return

            if linked_state.state == "playing":
                self._attr_state = MediaPlayerState.PLAYING
            elif linked_state.state == "paused":
                self._attr_state = MediaPlayerState.PAUSED
            elif linked_state.state == "idle":
                self._attr_state = MediaPlayerState.IDLE
            elif linked_state.state == "off":
                self._attr_state = MediaPlayerState.IDLE
            elif linked_state.state == "buffering":
                self._attr_state = MediaPlayerState.BUFFERING

            self._attr_media_title = linked_state.attributes.get("media_title")
            self._attr_media_artist = linked_state.attributes.get("media_artist")
            self._attr_media_album_name = linked_state.attributes.get(
                "media_album_name"
            )

            duration = linked_state.attributes.get("media_duration")
            if duration is not None:
                self._attr_media_duration = duration

            position = linked_state.attributes.get("media_position")
            if position is not None:
                self._attr_media_position = position
                self._attr_media_position_updated_at = (
                    linked_state.attributes.get("media_position_updated_at")
                    or dt_util.utcnow()
                )

            self._attr_media_image_url = linked_state.attributes.get(
                "entity_picture"
            ) or linked_state.attributes.get("media_image_url")

            _LOGGER.debug(
                "Updated from linked player %s: state=%s, title=%s, duration=%s, position=%s",
                entity_id,
                self._attr_state,
                self._attr_media_title,
                self._attr_media_duration,
                self._attr_media_position,
            )
        except (AttributeError, KeyError) as err:
            _LOGGER.debug(
                "Failed to get playback info from linked player %s: %s", entity_id, err
            )

    def _parse_message(self, data):
        """Parse the message from the speaker."""

        resource = data.get("header", {}).get("resource")
        body = data.get("body", {})
        if resource == "/audio/volume":
            self._parse_audio_volume(AudioVolume(body))
        elif resource == "/system/power/control":
            self._is_on = body.get("power") == "ON"
            if not self._is_on:
                self._attr_state = MediaPlayerState.OFF
                self._audio_codec = None
        elif resource == "/content/nowPlaying":
            self._parse_now_playing(ContentNowPlaying(body))
        elif resource == AUDIO_FORMAT_RESOURCE:
            self._parse_audio_format(body)
        elif resource == GROUPING_RESOURCE:
            self._parse_grouping(body)
        elif resource == "/bluetooth/sink/list":
            self._parse_bluetooth_sink_list(BluetoothSinkList(body))
        elif resource == "/bluetooth/sink/status":
            self._parse_bluetooth_sink_status(BluetoothSinkStatus(body))
        elif resource == "/bluetooth/source/status":
            self._parse_bluetooth_source_status(BluetoothSourceStatus(body))

        self.async_write_ha_state()

    def _parse_grouping(self, data: dict):
        active_groups = data.get("activeGroups", {})

        if len(active_groups) == 0:
            self._attr_group_members = []
            self._active_group_id = None
            return

        active_group = active_groups[0]

        # A product that left stays listed, marked as such (issue #146).
        left = {
            product.get("productId")
            for product in active_group.get("productStates") or []
            if product.get("status") in ("EXITING", "EXITED")
        }
        guids = [
            product.get("productId")
            for product in active_group.get("products") or []
            if product.get("productId") not in left
        ]

        if len(guids) == 0 or self._device_id in left:
            self._attr_group_members = []
            self._active_group_id = None
            return

        guids.sort(
            key=lambda guid: guid == active_group.get("groupMasterId"), reverse=True
        )

        # The group may include speakers that are not set up in Home Assistant.
        entities = self.hass.data[DOMAIN]["media_entities"]
        entity_ids = [entities[guid].entity_id for guid in guids if guid in entities]
        master = entities.get(active_group.get("groupMasterId"))
        self._group_master = master.entity_id if master else None

        self._attr_group_members = entity_ids
        self._active_group_id = active_group.get("activeGroupId")

    def _parse_audio_volume(self, data: AudioVolume):
        self._attr_volume_level = data.get("value", 0) / 100
        self._attr_is_volume_muted = data.get("muted")

    async def _refresh_audio_format(self) -> None:
        """Read the format the speaker is decoding, if it reports one at all."""
        if not self.speaker.has_capability(AUDIO_FORMAT_RESOURCE):
            return
        try:
            self._parse_audio_format(await self.coordinator.get_audio_format())
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Failed to get the audio format: %s", err)

    def _parse_audio_format(self, data: dict) -> None:
        """Describe the audio format the speaker is currently decoding."""
        codec = data.get("format") or data.get("type")
        if not codec:
            self._audio_codec = None
            return

        channels = data.get("channels")
        self._audio_codec = f"{codec} · {channels}" if channels else codec

    def _parse_now_playing(self, data: ContentNowPlaying):
        try:
            status = data.get("state", {}).get("status")
            match status:
                case "PLAY":
                    self._attr_state = MediaPlayerState.PLAYING
                case "PAUSED":
                    self._attr_state = MediaPlayerState.PAUSED
                case "BUFFERING" | "CONNECTING":
                    self._attr_state = MediaPlayerState.BUFFERING
                case (
                    "STOPPED"
                    | "CONNECTED"
                    | "DISCOVERABLE"
                    | "DISCONNECTED"
                    | "ERROR"
                    | None
                ):
                    if self._is_on:
                        self._attr_state = MediaPlayerState.IDLE
                    else:
                        self._attr_state = MediaPlayerState.OFF
                case _:
                    _LOGGER.warning("State not implemented: %s", status)
                    self._attr_state = MediaPlayerState.ON
        except AttributeError:
            self._attr_state = MediaPlayerState.ON

        self._now_playing_result: ContentNowPlaying = data
        self._attr_source = data.get("source", {}).get("sourceDisplayName", None)

        if self._attr_source == "Chromecast Built-in":
            return

        # Handle special case for TV source (needs to be determined before linked player check)
        if (
            data.get("container", {}).get("contentItem", {}).get("source") == "PRODUCT"
            and data.get("container", {}).get("contentItem", {}).get("sourceAccount")
            == "TV"
        ):
            self._attr_source = "TV"

        if data.get("source", {}).get("sourceID") == "BLUETOOTH":
            # Fetch active Bluetooth device asynchronously to avoid using await in sync parser
            if getattr(self, "hass", None) is not None:
                self.hass.async_create_task(
                    self._async_update_active_bluetooth_source()
                )
        else:
            for name, source_data in self._available_sources.items():
                if data.get("container", {}).get("contentItem", {}).get(
                    "source"
                ) == source_data.get("source"):
                    if source_data.get("source") in ("SPOTIFY", "AMAZON", "DEEZER"):
                        if data.get("container", {}).get("contentItem", {}).get(
                            "sourceAccount"
                        ) != source_data.get("accountId"):
                            continue
                    elif source_data.get("sourceAccount") != data.get(
                        "container", {}
                    ).get("contentItem", {}).get("sourceAccount"):
                        continue

                    self._attr_source = name
                    break

        linked_entity_id = self._linked_media_players.get(self._attr_source)
        if linked_entity_id:
            self._update_from_linked_media_player(linked_entity_id)
            return

        self._attr_media_title = data.get("metadata", {}).get("trackName")
        self._attr_media_artist = data.get("metadata", {}).get("artist")
        self._attr_media_album_name = data.get("metadata", {}).get("album")
        self._attr_media_duration = int(data.get("metadata", {}).get("duration", 999))
        self._attr_media_position = int(data.get("state", {}).get("timeIntoTrack", 0))
        self._attr_media_position_updated_at = dt_util.utcnow()
        self._attr_media_image_url = (
            data.get("track", {}).get("contentItem", {}).get("containerArt")
        )

        if self._attr_source == "TV":
            self._attr_media_title = "TV"
            self._attr_media_album_name = None
            self._attr_media_artist = None
            self._attr_media_duration = None
            self._attr_media_position = None
            self._attr_media_image_url = None

    def _parse_bluetooth_sink_list(self, data: BluetoothSinkList) -> None:
        """Parse Bluetooth sink list."""
        devices = data.get("devices", [])
        for device in devices:
            mac = device.get("mac", "")
            name = device.get("name", "Unknown Device")
            if mac:
                self._bluetooth_devices[mac] = {
                    "name": name,
                    "mac": mac,
                    "device_class": device.get("deviceClass", ""),
                    "type": "sink",
                }

    def _parse_bluetooth_sink_status(self, data: BluetoothSinkStatus) -> None:
        """Parse Bluetooth sink status."""
        active_device = data.get("activeDevice")

        # Update Bluetooth devices from status
        devices = data.get("devices", [])
        for device in devices:
            mac = device.get("mac", "")
            name = device.get("name", "Unknown Device")
            if mac:
                self._bluetooth_devices[mac] = {
                    "name": name,
                    "mac": mac,
                    "device_class": device.get("deviceClass", ""),
                    "type": "sink",
                    "active": mac == active_device,
                }

        # Update source list with Bluetooth devices
        self._update_bluetooth_source_list()

        if (
            self._bluetooth_is_playing()
            and active_device
            and active_device in self._bluetooth_devices
        ):
            bluetooth_device = self._bluetooth_devices[active_device]
            self._attr_source = f"Bluetooth: {bluetooth_device['name']}"

    def _bluetooth_is_playing(self) -> bool:
        """Return whether now playing reports Bluetooth as the active source."""
        now_playing = self._now_playing_result or {}
        return now_playing.get("source", {}).get("sourceID") == "BLUETOOTH"

    def _parse_bluetooth_source_status(self, data: BluetoothSourceStatus) -> None:
        """Parse Bluetooth source status."""
        devices = data.get("devices", [])
        for device in devices:
            mac = device.get("mac", "")
            name = device.get("name", "Unknown Device")
            if mac:
                self._bluetooth_devices[mac] = {
                    "name": name,
                    "mac": mac,
                    "device_class": device.get("deviceClass", ""),
                    "type": "source",
                }

        # Update source list with Bluetooth devices
        self._update_bluetooth_source_list()

    def _update_bluetooth_source_list(self) -> None:
        """Update the source list with Bluetooth devices."""
        # Remove old Bluetooth sources
        self._attr_source_list = [  # pyright: ignore[reportIncompatibleVariableOverride]
            source
            for source in self._attr_source_list
            if not source.startswith("Bluetooth:")
        ]

        # Add Bluetooth devices to source list
        for device in self._bluetooth_devices.values():
            bluetooth_source = f"Bluetooth: {device['name']}"
            if bluetooth_source not in self._attr_source_list:
                self._attr_source_list.append(bluetooth_source)

    async def _async_read_bluetooth(
        self, resource: str, read: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any] | None:
        """Read a Bluetooth resource, or None if the speaker cannot provide it."""
        if not self.speaker.has_capability(resource):
            return None
        try:
            return await read()
        except (
            ConnectionError,
            TimeoutError,
            BoseFunctionNotSupportedException,
        ) as err:
            _LOGGER.debug("Failed to read %s: %s", resource, err)
            return None

    async def _async_update_active_bluetooth_source(self) -> None:
        """Async helper to fetch active Bluetooth device and update source."""
        status_dict = await self._async_read_bluetooth(
            "/bluetooth/sink/status", self.coordinator.get_bluetooth_sink_status
        )
        if status_dict is None:
            return

        active_device = None
        ad = None
        if isinstance(status_dict, dict):
            ad = status_dict.get("activeDevice")
        else:
            get_fn = getattr(status_dict, "get", None)
            if callable(get_fn):
                try:
                    ad = get_fn("activeDevice")
                except Exception:  # noqa: BLE001
                    ad = None

        active_device = ad if isinstance(ad, str) else None

        if active_device and active_device in self._bluetooth_devices:
            bluetooth_device = self._bluetooth_devices[active_device]
            self._attr_source = f"Bluetooth: {bluetooth_device['name']}"
            self.async_write_ha_state()
            if self._attr_source not in self._attr_source_list:
                self._attr_source_list.append(self._attr_source)

    async def async_update(self) -> None:
        """Fetch new state data from the speaker."""
        data_dict = await self.coordinator.get_now_playing()
        data = ContentNowPlaying(data_dict)
        self._parse_now_playing(data)

        volume_dict = await self.coordinator.get_audio_volume()
        volume_data = AudioVolume(volume_dict)
        self._parse_audio_volume(volume_data)

        await self._refresh_audio_format()

        # Refresh Bluetooth information. Speakers support these independently,
        # and one that is missing must not skip the others or the sources (#129).
        if (
            data := await self._async_read_bluetooth(
                "/bluetooth/sink/status", self.coordinator.get_bluetooth_sink_status
            )
        ) is not None:
            self._parse_bluetooth_sink_status(BluetoothSinkStatus(data))
        if (
            data := await self._async_read_bluetooth(
                "/bluetooth/sink/list", self.coordinator.get_bluetooth_sink_list
            )
        ) is not None:
            self._parse_bluetooth_sink_list(BluetoothSinkList(data))
        if (
            data := await self._async_read_bluetooth(
                "/bluetooth/source/status",
                self.coordinator.get_bluetooth_source_status,
            )
        ) is not None:
            self._parse_bluetooth_source_status(BluetoothSourceStatus(data))

        # Refresh available sources (build human readable list)
        sources = await self.coordinator.get_sources()
        for source in sources.get("sources", []):
            is_available = source.get("status") in ("AVAILABLE", "NOT_CONFIGURED")
            is_tv_source = (
                source.get("sourceName") == "PRODUCT"
                and source.get("sourceAccountName") == "TV"
            )
            if (
                (is_available or is_tv_source)
                and source.get("sourceAccountName")
                and source.get("sourceName")
            ):
                if source.get("sourceName", None) in (
                    "AMAZON",
                    "SPOTIFY",
                    "DEEZER",
                ) and source.get("sourceAccountName", None) not in (
                    "AlexaUserName",
                    "SpotifyConnectUserName",
                    "DeezerUserName",
                ):
                    display = f"{source.get('sourceName', None).capitalize()}: {source.get('sourceAccountName', None)}"
                    self._available_sources[display] = {
                        "source": source.get("sourceName", None),
                        "sourceAccount": source.get("sourceAccountName", None),
                        "accountId": source.get("accountId", None),
                    }

                for key, value in self._available_sources.items():
                    if (
                        source.get("sourceName", None) == value["source"]
                        and source.get("sourceAccountName", None)
                        == value["sourceAccount"]
                    ):
                        if key not in self._attr_source_list:
                            self._attr_source_list.append(key)
            elif (
                source.get("sourceName") == "AUX"
                and source.get("sourceAccountName") == "AUX"
            ):
                if "AUX" not in self._attr_source_list:
                    self._attr_source_list.append("AUX")

        if self.speaker.has_capability(GROUPING_RESOURCE):
            active_groups = await self.coordinator.get_active_groups()
            self._parse_grouping({"activeGroups": active_groups})

        if self._has_linked_media_player():
            linked_entity_id = self._linked_media_players.get(self._attr_source)
            if linked_entity_id:
                self._update_from_linked_media_player(linked_entity_id)

        self.async_write_ha_state()

    async def async_select_source(self, source: str) -> None:
        """Select an input source on the speaker."""
        original_source = source
        for orig, renamed in self._source_renames.items():
            if renamed == source:
                original_source = orig
                break

        # Check if it's a Bluetooth source
        if original_source.startswith("Bluetooth:"):
            device_name = original_source.replace("Bluetooth: ", "")
            # Find the device by name
            for device in self._bluetooth_devices.values():
                if device["name"] == device_name:
                    try:
                        await self.speaker.connect_bluetooth_sink_device(device["mac"])
                        self._attr_source = original_source
                        self.async_write_ha_state()
                    except (ConnectionError, TimeoutError) as err:
                        raise ServiceValidationError(
                            translation_domain=DOMAIN,
                            translation_key="bluetooth_connect_failed",
                            translation_placeholders={
                                "device_name": device_name,
                                "error": str(err),
                            },
                        ) from err
                    return
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="bluetooth_device_not_found",
                translation_placeholders={"device_name": device_name},
            )

        # Handle regular sources
        if original_source not in self._available_sources:
            _LOGGER.warning(
                "Source '%s' not found in available sources: %s",
                original_source,
                list(self._available_sources.keys()),
            )
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="source_not_found",
                translation_placeholders={
                    "source_name": source,
                    "available_sources": ", ".join(self._available_sources.keys()),
                },
            )

        source_data = self._available_sources[original_source]

        if not source_data.get("source") or not source_data.get("sourceAccount"):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="source_not_configured",
                translation_placeholders={"source_name": source},
            )

        result = await self.speaker.set_source(
            source_data.get("source", ""), source_data.get("sourceAccount", "")
        )
        self._parse_now_playing(ContentNowPlaying(result))
        self.async_write_ha_state()

    async def async_turn_on(self) -> None:
        """Turn on the speaker."""
        await self.speaker.set_power_state(True)
        self._is_on = True
        self._attr_state = MediaPlayerState.IDLE
        self.async_write_ha_state()

    async def async_turn_off(self) -> None:
        """Turn off the speaker."""
        await self.speaker.set_power_state(False)
        self._is_on = False
        self._attr_state = MediaPlayerState.OFF
        self.async_write_ha_state()

    async def async_media_stop(self) -> None:
        """Stop the playback."""
        await self.speaker.pause()
        self._attr_state = MediaPlayerState.IDLE
        self.async_write_ha_state()

    async def async_set_volume_level(self, volume: float) -> None:
        """Set volume level (0.0 to 1.0)."""
        await self.speaker.set_audio_volume(int(volume * 100))
        self._attr_volume_level = volume
        self.async_write_ha_state()

    def _apply_volume_step(self, result: AudioVolume) -> None:
        """Show the volume a step reports; the notification follows anyway."""
        if isinstance(result, dict) and result.get("value") is not None:
            self._parse_audio_volume(result)
            self.async_write_ha_state()

    async def async_volume_up(self) -> None:
        """Raise the volume by the speaker's own step."""
        if not self.speaker.has_capability("/audio/volume/increment"):
            await super().async_volume_up()
            return
        self._apply_volume_step(await self.speaker.volume_up())

    async def async_volume_down(self) -> None:
        """Lower the volume by the speaker's own step."""
        if not self.speaker.has_capability("/audio/volume/decrement"):
            await super().async_volume_down()
            return
        self._apply_volume_step(await self.speaker.volume_down())

    async def async_mute_volume(self, mute: bool) -> None:
        """Send mute command."""
        await self.speaker.set_audio_volume_muted(mute)
        self._attr_is_volume_muted = mute
        self.async_write_ha_state()

    async def async_media_play(self) -> None:
        """Play the current media."""
        linked_entity_id = self._linked_media_players.get(self._attr_source)
        if linked_entity_id:
            await self.hass.services.async_call(
                "media_player",
                "media_play",
                {"entity_id": linked_entity_id},
                blocking=True,
            )
            return

        await self.speaker.play()
        self._attr_state = MediaPlayerState.PLAYING
        self.async_write_ha_state()

    async def async_media_pause(self) -> None:
        """Pause the current media."""
        linked_entity_id = self._linked_media_players.get(self._attr_source)
        if linked_entity_id:
            await self.hass.services.async_call(
                "media_player",
                "media_pause",
                {"entity_id": linked_entity_id},
                blocking=True,
            )
            return

        await self.speaker.pause()
        self._attr_state = MediaPlayerState.PAUSED
        self.async_write_ha_state()

    async def async_media_next_track(self) -> None:
        """Skip to the next track."""
        linked_entity_id = self._linked_media_players.get(self._attr_source)
        if linked_entity_id:
            await self.hass.services.async_call(
                "media_player",
                "media_next_track",
                {"entity_id": linked_entity_id},
                blocking=True,
            )
            return

        await self.speaker.skip_next()
        self.async_write_ha_state()

    async def async_media_previous_track(self) -> None:
        """Skip to the previous track."""
        linked_entity_id = self._linked_media_players.get(self._attr_source)
        if linked_entity_id:
            await self.hass.services.async_call(
                "media_player",
                "media_previous_track",
                {"entity_id": linked_entity_id},
                blocking=True,
            )
            return

        await self.speaker.skip_previous()
        self.async_write_ha_state()

    async def async_media_seek(self, position: float) -> None:
        """Seek the media to a specific location."""
        linked_entity_id = self._linked_media_players.get(self._attr_source)
        if linked_entity_id:
            await self.hass.services.async_call(
                "media_player",
                "media_seek",
                {"entity_id": linked_entity_id, "seek_position": position},
                blocking=True,
            )
            return

        await self.speaker.seek(position)
        self.async_write_ha_state()

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        """Play media using Chromecast functionality."""
        # Handle media_source
        if media_source.is_media_source_id(media_id):
            play_item = await media_source.async_resolve_media(
                self.hass, media_id, self.entity_id
            )
            media_id = play_item.url

        # Process the media URL for local serving if needed
        media_id = async_process_play_media_url(self.hass, media_id)

        _LOGGER.info(
            "Playing media via Chromecast: type=%s, url=%s", media_type, media_id
        )

        try:
            if self._chromecast_device is None or self._media_controller is None:
                await self._async_setup_chromecast()

            # Check if Chromecast device is available
            if self._chromecast_device is None or self._media_controller is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="chromecast_not_available",
                    translation_placeholders={"speaker_ip": str(self._speaker_ip)},
                )

            content_type = self._get_content_type(media_type, media_id)
            await self.hass.async_add_executor_job(
                self._media_controller.play_media, media_id, content_type
            )

            self._attr_media_title = (
                media_id.split("/")[-1] if "/" in media_id else media_id
            )
            self._attr_source = "Chromecast built-in"
            self._attr_state = MediaPlayerState.PLAYING
            self.async_write_ha_state()

            _LOGGER.info("Successfully started Chromecast playback for %s", media_id)

        except Exception as err:
            _LOGGER.error("Failed to play media via Chromecast: %s", err)
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="media_playback_failed",
                translation_placeholders={
                    "media_id": media_id,
                    "error": str(err),
                },
            ) from err

    async def async_will_remove_from_hass(self) -> None:
        """Close the Chromecast connection, which nothing else closes (#125)."""
        await super().async_will_remove_from_hass()
        device = self._chromecast_device
        self._chromecast_device = None
        self._media_controller = None
        if device is not None:
            try:
                await self.hass.async_add_executor_job(device.disconnect, 5)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Could not close the Chromecast connection cleanly")

    async def _async_setup_chromecast(self, secondTry=False) -> None:
        """Set up Chromecast device for media playback."""
        if self._speaker_ip is None:
            _LOGGER.warning("No speaker IP available for Chromecast setup")
            return

        try:
            _LOGGER.debug("Discovering Chromecast on %s", self._speaker_ip)

            # Get Home Assistant's shared Zeroconf instance
            zc = await zeroconf.async_get_instance(self.hass)

            # Create a simple cast listener to handle discovered devices
            def cast_listener(uuid, service):
                """Handle discovered cast device."""
                if uuid in browser.devices:
                    device = browser.devices[uuid]
                    if device.host == self._speaker_ip:
                        _LOGGER.debug(
                            "Found matching Chromecast device: %s", device.friendly_name
                        )

            # Create browser and start discovery using shared Zeroconf instance
            browser = await self.hass.async_add_executor_job(
                CastBrowser, SimpleCastListener(cast_listener), zc
            )

            await self.hass.async_add_executor_job(browser.start_discovery)

            # Wait a bit for discovery to find devices
            await asyncio.sleep(3)

            # Look for a Chromecast device on the same IP as our Bose speaker
            chromecast_found = False
            for uuid, device in browser.devices.items():
                if device.host == self._speaker_ip:
                    # Create chromecast instance
                    self._chromecast_device = await self.hass.async_add_executor_job(
                        pychromecast.get_chromecast_from_cast_info, device, zc
                    )
                    self._media_controller = self._chromecast_device.media_controller
                    _LOGGER.info(
                        "Found Chromecast device at %s: %s",
                        self._speaker_ip,
                        device.friendly_name,
                    )
                    chromecast_found = True
                    break

            if self._chromecast_device:
                await self.hass.async_add_executor_job(self._chromecast_device.wait)
                _LOGGER.debug("Chromecast device connected successfully")
            elif not chromecast_found:
                _LOGGER.debug(
                    "Chromecast device not found for Bose speaker at %s",
                    self._speaker_ip,
                )
                auto_enable = self._config_entry.options.get(
                    CONF_CHROMECAST_AUTO_ENABLE, True
                )
                if not secondTry and auto_enable:
                    await self.speaker.set_chromecast(True)
                    # Stop discovery before retrying
                    await self.hass.async_add_executor_job(
                        discovery.stop_discovery, browser
                    )
                    await self._async_setup_chromecast(True)
                    return

                if not auto_enable:
                    _LOGGER.debug(
                        "Chromecast auto-enable is disabled, skipping automatic activation"
                    )
                    _LOGGER.info(
                        "Chromecast is not enabled on the BOSE speaker. Without Chromecast enabled, media playback / TTS will not work. Either enable Chromecast manually via the Bose app, or enable automatic Chromecast activation in the integration options."
                    )
                else:
                    _LOGGER.warning(
                        "No Chromecast device found for Bose speaker after enabling Chromecast"
                    )

            # Stop discovery
            await self.hass.async_add_executor_job(discovery.stop_discovery, browser)

        except (ConnectionError, TimeoutError, OSError, AttributeError) as err:
            _LOGGER.error("Error setting up Chromecast: %s", err)

    def _get_content_type(self, media_type: MediaType | str, media_url: str) -> str:
        """Determine the appropriate content type for Chromecast."""
        # If media_type is already specific, use it
        if isinstance(media_type, str) and "/" in media_type:
            return media_type

        # Determine content type from URL extension or media_type
        media_url_lower = media_url.lower()

        if media_type == MediaType.MUSIC or any(
            media_url_lower.endswith(ext)
            for ext in [".mp3", ".wav", ".flac", ".m4a", ".aac"]
        ):
            return "audio/mpeg"

        if media_type == MediaType.VIDEO or any(
            media_url_lower.endswith(ext) for ext in [".mp4", ".avi", ".mkv", ".webm"]
        ):
            return "video/mp4"

        if media_url_lower.endswith(".m3u8"):
            return "application/x-mpegURL"

        if media_url_lower.endswith(".pls"):
            return "audio/x-scpls"

        # Default to audio for unknown types
        return "audio/mpeg"

    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Implement the websocket media browsing helper."""
        return await media_source.async_browse_media(
            self.hass,
            media_content_id,
            # Filter to only show audio content that the speaker can likely play
            content_filter=lambda item: (
                item.media_content_type.startswith("audio/")
                or item.media_content_type == MediaType.MUSIC
                or item.media_class in {"music", "podcast", "audiobook"}
            ),
        )

    async def async_join_players(self, group_members: list[str]) -> None:
        """Join `group_members` as a player group with the current player."""
        new_members = [
            entity_id
            for entity_id in group_members
            if entity_id != self.entity_id and entity_id not in self._attr_group_members
        ]
        if not new_members:
            return

        registry = er.async_get(self.hass)
        entities = [registry.async_get(entity_id) for entity_id in new_members]

        guids = [
            self.hass.data[DOMAIN][entity.config_entry_id]
            .get("system_info", {})
            .get("guid", None)
            for entity in entities
        ]

        if self._active_group_id is not None:
            master_id = self._group_master

            if master_id is not None and master_id != self.entity_id:
                _LOGGER.warning(
                    "Speakers can only join the master of the group, which is %s",
                    master_id,
                )
                _LOGGER.warning("Running action on master speaker")
                master: BoseSpeaker = self.hass.data[DOMAIN][
                    registry.async_get(master_id).config_entry_id
                ]["speaker"]
                with _grouping_errors():
                    await master.add_to_active_group(self._active_group_id, guids)
                return

            with _grouping_errors():
                await self.speaker.add_to_active_group(self._active_group_id, guids)
        else:
            with _grouping_errors():
                await self.speaker.set_active_group(guids)
        self.async_write_ha_state()

    async def async_unjoin_player(self) -> None:
        """Unjoin the player from a group."""

        if not self._attr_group_members:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_in_group",
                translation_placeholders={"entity_id": self.entity_id},
            )

        master_entity_id = self._group_master

        if self.entity_id == master_entity_id:
            with _grouping_errors():
                await self.speaker.stop_active_groups()
        elif self._active_group_id is not None and self.speaker.has_capability(
            "/grouping/activeGroups/leave"
        ):
            # Leaving needs no master, so it also works while the master is
            # offline or belongs to another config entry.
            with _grouping_errors():
                await self.speaker.leave_active_group(self._active_group_id)
        else:
            master_entity = (
                er.async_get(self.hass).async_get(master_entity_id)
                if master_entity_id
                else None
            )
            if master_entity is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="master_not_found",
                    translation_placeholders={"entity_id": master_entity_id or "?"},
                )
            master_speaker = self.hass.data[DOMAIN][master_entity.config_entry_id][
                "speaker"
            ]
            with _grouping_errors():
                await master_speaker.remove_from_active_group(
                    self._active_group_id, [self._device_id]
                )

    def _has_linked_media_player(self) -> bool:
        """Check if current source has a linked media player."""
        return self._attr_source in self._linked_media_players

    @property
    def should_poll(self) -> bool:
        """Return True if entity has to be polled for state.

        Poll more frequently when a linked media player is active to keep
        position and state in sync.
        """
        return self._has_linked_media_player()

    @property
    def source(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the current input source with renamed display name."""
        if self._attr_source is None:
            return None
        return self._get_source_display_name(self._attr_source)

    @property
    def source_list(self) -> list[str] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the list of available input sources."""
        renamed_list = [
            self._get_source_display_name(source) for source in self._attr_source_list
        ]

        if self._attr_source == "Chromecast built-in":
            return ["Chromecast built-in"] + renamed_list

        return renamed_list

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        """Return the audio format the speaker is currently decoding."""
        return {"audio_codec": self._audio_codec}

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the features supported by this media player."""
        now = self._now_playing_result or {}

        def _can(key: str) -> bool:
            if isinstance(now, dict):
                state = now.get("state") or {}
                return bool(state.get(key, False))

            state = getattr(now, "state", None)
            if isinstance(state, dict):
                return bool(state.get(key, False))

            get_fn = getattr(now, "get", None)
            if callable(get_fn):
                try:
                    state = get_fn("state", {})
                except (AttributeError, TypeError):
                    return False
                if isinstance(state, dict):
                    return bool(state.get(key, False))
                return False

            return bool(getattr(state, key, False))

        base_features = (
            MediaPlayerEntityFeature.TURN_OFF
            | MediaPlayerEntityFeature.TURN_ON
            | MediaPlayerEntityFeature.PLAY
            | MediaPlayerEntityFeature.VOLUME_SET
            | MediaPlayerEntityFeature.VOLUME_STEP
            | MediaPlayerEntityFeature.VOLUME_MUTE
            | MediaPlayerEntityFeature.SELECT_SOURCE
        )
        if self.speaker.has_capability(GROUPING_RESOURCE):
            base_features |= MediaPlayerEntityFeature.GROUPING

        if not now:
            return base_features

        return (
            base_features
            | (MediaPlayerEntityFeature.NEXT_TRACK if _can("canSkipNext") else 0)
            | (MediaPlayerEntityFeature.PAUSE if _can("canPause") else 0)
            | (
                MediaPlayerEntityFeature.PREVIOUS_TRACK
                if _can("canSkipPrevious")
                else 0
            )
            | (MediaPlayerEntityFeature.SEEK if _can("canSeek") else 0)
            | (MediaPlayerEntityFeature.STOP if _can("canStop") else 0)
            | (
                (
                    MediaPlayerEntityFeature.PLAY_MEDIA
                    | MediaPlayerEntityFeature.BROWSE_MEDIA
                )
                if self._chromecast_device is not None
                else 0
            )
        )

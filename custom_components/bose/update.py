"""Support for Bose software updates."""

from typing import Any, cast

from pybose.BoseResponse import SystemUpdateStatus
from pybose.BoseSpeaker import BoseSpeaker

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import _LOGGER, DOMAIN
from .entity import BoseBaseEntity

UPDATE_STATUS = "/system/update/status"
UPDATE_START = "/system/update/start"

# Statuses in which the speaker is not working on an update.
IDLE_STATUSES = {
    "UP_TO_DATE",
    "CHECKING_FOR_CLOUD_UPDATE",
    "UPDATE_AVAILABLE",
    "IDLE",
    "NONE",
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Bose update entity."""
    speaker: BoseSpeaker = hass.data[DOMAIN][config_entry.entry_id]["speaker"]
    system_info = hass.data[DOMAIN][config_entry.entry_id]["system_info"]

    if speaker.has_capability(UPDATE_STATUS):
        async_add_entities(
            [BoseUpdateEntity(speaker, system_info.get("softwareVersion"))],
            update_before_add=True,
        )


class BoseUpdateEntity(BoseBaseEntity, UpdateEntity):
    """The speaker's software, updated from the Bose cloud."""

    _attr_translation_key = "firmware"

    def __init__(self, speaker: BoseSpeaker, installed_version: str | None) -> None:
        """Initialize the update entity."""
        BoseBaseEntity.__init__(self, speaker)
        self._attr_installed_version = installed_version
        self._attr_latest_version = installed_version
        if speaker.has_capability(UPDATE_START):
            self._attr_supported_features = (
                UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
            )

    def _parse_message(self, data: dict[str, Any]) -> None:
        """Follow the update status the speaker pushes."""
        header = data.get("header", {})
        body = data.get("body") or {}
        if header.get("resource") == UPDATE_STATUS:
            self._parse_status(cast(SystemUpdateStatus, body))
        elif header.get("resource") == "/system/info" and body.get("softwareVersion"):
            self._attr_installed_version = body["softwareVersion"]
        else:
            return
        self._write_state()

    def _parse_status(self, status: SystemUpdateStatus) -> None:
        """Take the available version and the progress from a status."""
        self._attr_available = True
        self._attr_latest_version = (
            status.get("availableVersion") or self._attr_installed_version
        )
        in_progress = status.get("status", "UP_TO_DATE") not in IDLE_STATUSES
        self._attr_in_progress = in_progress
        percent = status.get("percent")
        self._attr_update_percentage = percent if in_progress and percent else None

    def _write_state(self) -> None:
        """Write the state, but only once Home Assistant knows the entity."""
        if self.hass is not None and self.entity_id:
            self.async_write_ha_state()

    async def async_update(self) -> None:
        """Read the update status."""
        try:
            status = await self.speaker.get_update_status()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Cannot read the update status", exc_info=True)
            self._attr_available = False
            return
        self._parse_status(status)

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Install the available update now."""
        await self.speaker.start_update()
        self._attr_in_progress = True
        self._write_state()

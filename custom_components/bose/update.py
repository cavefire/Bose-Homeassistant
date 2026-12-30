"""Support for Bose software updates."""

from typing import Any, cast

from pybose.BoseResponse import SystemUpdateStatus
from pybose.BoseSpeaker import BoseSpeaker

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import _LOGGER, DOMAIN
from .entity import BoseBaseEntity

UPDATE_STATUS = "/system/update/status"
UPDATE_START = "/system/update/start"

# Statuses in which the speaker is working on an update. In all others it checks for
# one, waits to install a downloaded one (INSTALLATION_PENDING) or has failed (ERROR).
ACTIVE_STATUSES = {"DOWNLOADING", "INSTALLING"}

# Reported as the available version while the speaker does not know one.
NO_VERSION = "0.0.0"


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
    _last_status: str | None = None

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
            self._set_installed_version(body["softwareVersion"])
        else:
            return
        self._write_state()

    def _set_installed_version(self, version: str) -> None:
        """Take the installed version, also for the device page."""
        self._attr_installed_version = version
        device = self.device_entry
        if device is not None and device.sw_version != version:
            dr.async_get(self.hass).async_update_device(device.id, sw_version=version)

    def _parse_status(self, status: SystemUpdateStatus) -> None:
        """Take the available version and the progress from a status."""
        self._attr_available = True
        available = status.get("availableVersion")
        self._attr_latest_version = (
            available
            if available and available != NO_VERSION
            else self._attr_installed_version
        )
        current = status.get("status")
        if current != self._last_status:
            self._last_status = current
            _LOGGER.debug("Update status: %s", status)
            if current == "ERROR":
                _LOGGER.warning(
                    "The speaker reports a failed firmware update: %s",
                    status.get("errorMessage") or "no details given",
                )
        in_progress = current in ACTIVE_STATUSES
        self._attr_in_progress = in_progress
        percent = status.get("percent")
        self._attr_update_percentage = percent if in_progress and percent else None

    def _write_state(self) -> None:
        """Write the state, but only once Home Assistant knows the entity."""
        if self.hass is not None and self.entity_id:
            self.async_write_ha_state()

    async def async_update(self) -> None:
        """Read the update status, and the installed version while an update is due.

        The speaker reboots to finish an update. Reconnecting does not read the
        installed version again, so the update would stay on offer (issue #151).
        """
        info = None
        try:
            status = await self.speaker.get_update_status()
            if self._attr_latest_version != self._attr_installed_version:
                info = await self.speaker.get_system_info()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Cannot read the update status", exc_info=True)
            self._attr_available = False
            return
        if info and info.get("softwareVersion"):
            self._set_installed_version(info["softwareVersion"])
        self._parse_status(status)

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Install the available update now."""
        await self.speaker.start_update()
        self._attr_in_progress = True
        self._write_state()

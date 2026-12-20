"""Support for Bose battery, WiFi, and network status sensors."""

from pybose.BoseResponse import Battery, NetworkStatus, NetworkTypeEnum, WifiStatus

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import SIGNAL_STRENGTH_DECIBELS_MILLIWATT
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from pybose import BoseSpeaker

from .bose.battery import BoseBatteryBase
from .bose.network import BoseNetworkBase
from .bose.wifi import BoseWifiBase
from .const import _LOGGER, DOMAIN
from .entity import BoseBaseEntity


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Bose battery, WiFi, and network sensors if supported."""
    speaker = hass.data[DOMAIN][config_entry.entry_id]["speaker"]
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]

    entities = []

    if speaker.has_capability("/system/battery"):
        entities.extend(
            [
                BoseBatteryLevelSensor(speaker, config_entry, hass, coordinator),
                BoseBatteryTimeTillEmpty(speaker, config_entry, hass, coordinator),
                BoseBatteryTimeTillFull(speaker, config_entry, hass, coordinator),
            ]
        )

    if speaker.has_capability("/network/status"):
        try:
            network_data = await coordinator.get_network_status()
            # Only add the network sensors if the speaker lets us read the
            # status; some refuse it ("User not authorized for LAN").
            entities.extend(
                [
                    BoseNetworkTypeSensor(speaker, config_entry, hass, coordinator),
                    BoseNetworkIpSensor(speaker, config_entry, hass, coordinator),
                ]
            )
            network_status = NetworkStatus(network_data)
            primary_name = network_status.get("primary")

            is_wireless_primary = False
            for interface in network_status.get("interfaces", []):
                if interface.get("type") == primary_name:
                    if interface.get("type") == NetworkTypeEnum.WIRELESS:
                        is_wireless_primary = True
                    break

            if is_wireless_primary and speaker.has_capability("/network/wifi/status"):
                entities.extend(
                    [
                        BoseWifiSignalSensor(speaker, config_entry, hass, coordinator),
                        BoseWifiSsidSensor(speaker, config_entry, hass, coordinator),
                    ]
                )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Not adding network sensors for %s: %s", config_entry.data["ip"], err
            )

    if speaker.has_capability("/video/format"):
        entities.append(BoseVideoFormatSensor(speaker))

    if entities:
        async_add_entities(entities, update_before_add=True)


class BoseBatteryLevelSensor(BoseBaseEntity, BoseBatteryBase, SensorEntity):
    """Sensor for battery level."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry,
        hass: HomeAssistant,
        coordinator,
    ) -> None:
        """Initialize battery level sensor."""
        BoseBaseEntity.__init__(self, speaker)
        BoseBatteryBase.__init__(self, speaker, config_entry, hass, coordinator)
        self._attr_translation_key = "battery_level"
        self._attr_native_unit_of_measurement = "%"
        self._attr_device_class = SensorDeviceClass.BATTERY

    def update_from_battery_status(self, battery_status: Battery):
        """Update sensor state."""
        self._attr_native_value = battery_status.get("percent", 0)


class BoseBatteryTimeTillFull(BoseBaseEntity, BoseBatteryBase, SensorEntity):
    """Sensor for time till full charge."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry,
        hass: HomeAssistant,
        coordinator,
    ) -> None:
        """Initialize charging state sensor."""
        BoseBaseEntity.__init__(self, speaker)
        BoseBatteryBase.__init__(self, speaker, config_entry, hass, coordinator)
        self._attr_translation_key = "time_till_full"
        self._attr_device_class = SensorDeviceClass.DURATION
        self._attr_native_unit_of_measurement = "min"

    def update_from_battery_status(self, battery_status: Battery):
        """Update sensor state."""
        if battery_status.get("minutesToFull") == 65535:
            if battery_status.get("percent", 0) == 100:
                self._attr_native_value = 0
            else:
                self._attr_native_value = None
        else:
            self._attr_native_value = battery_status.get("minutesToFull", 0)


class BoseBatteryTimeTillEmpty(BoseBaseEntity, BoseBatteryBase, SensorEntity):
    """Sensor for time till full charge."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry,
        hass: HomeAssistant,
        coordinator,
    ) -> None:
        """Initialize charging state sensor."""
        BoseBaseEntity.__init__(self, speaker)
        BoseBatteryBase.__init__(self, speaker, config_entry, hass, coordinator)
        self._attr_translation_key = "time_till_empty"
        self._attr_device_class = SensorDeviceClass.DURATION
        self._attr_native_unit_of_measurement = "min"

    def update_from_battery_status(self, battery_status: Battery):
        """Update sensor state."""
        if battery_status.get("minutesToEmpty") == 65535:
            if battery_status.get("percent", 0) == 0:
                self._attr_native_value = 0
            else:
                self._attr_native_value = None
        else:
            self._attr_native_value = battery_status.get("minutesToEmpty")


class BoseWifiSignalSensor(BoseBaseEntity, BoseWifiBase, SensorEntity):
    """Sensor for WiFi signal strength."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry,
        hass: HomeAssistant,
        coordinator,
    ) -> None:
        """Initialize WiFi signal sensor."""
        BoseBaseEntity.__init__(self, speaker)
        BoseWifiBase.__init__(self, speaker, config_entry, hass, coordinator)
        self._attr_translation_key = "wifi_signal"
        self._attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
        self._attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_entity_category = None

    def update_from_wifi_status(self, wifi_status: WifiStatus):
        """Update sensor state."""
        self._attr_native_value = wifi_status.get("signalDbm")


class BoseWifiSsidSensor(BoseBaseEntity, BoseWifiBase, SensorEntity):
    """Sensor for WiFi SSID."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry,
        hass: HomeAssistant,
        coordinator,
    ) -> None:
        """Initialize WiFi SSID sensor."""
        BoseBaseEntity.__init__(self, speaker)
        BoseWifiBase.__init__(self, speaker, config_entry, hass, coordinator)
        self._attr_translation_key = "wifi_ssid"
        self._attr_icon = "mdi:wifi"
        self._attr_entity_category = None

    def update_from_wifi_status(self, wifi_status: WifiStatus):
        """Update sensor state."""
        self._attr_native_value = wifi_status.get("ssid")


class BoseNetworkTypeSensor(BoseBaseEntity, BoseNetworkBase, SensorEntity):
    """Sensor for primary network type."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry,
        hass: HomeAssistant,
        coordinator,
    ) -> None:
        """Initialize network type sensor."""
        BoseBaseEntity.__init__(self, speaker)
        BoseNetworkBase.__init__(self, speaker, config_entry, hass, coordinator)
        self._attr_translation_key = "network_type"
        self._attr_icon = "mdi:network"
        self._attr_entity_category = None

    def update_from_network_status(self, network_status: NetworkStatus):
        """Update sensor state."""
        primary_name = network_status.get("primary")

        for interface in network_status.get("interfaces", []):
            if interface.get("type") == primary_name:
                network_type = interface.get("type", "UNKNOWN")
                if network_type == NetworkTypeEnum.WIRELESS:
                    self._attr_native_value = "WiFi"
                elif network_type == NetworkTypeEnum.WIRED_ETH:
                    self._attr_native_value = "Ethernet"
                elif network_type == NetworkTypeEnum.WIRED_USB:
                    self._attr_native_value = "USB"
                else:
                    self._attr_native_value = str(network_type)
                break


class BoseNetworkIpSensor(BoseBaseEntity, BoseNetworkBase, SensorEntity):
    """Sensor for primary network IP address."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry,
        hass: HomeAssistant,
        coordinator,
    ) -> None:
        """Initialize network IP sensor."""
        BoseBaseEntity.__init__(self, speaker)
        BoseNetworkBase.__init__(self, speaker, config_entry, hass, coordinator)
        self._attr_translation_key = "network_ip"
        self._attr_icon = "mdi:ip-network"
        self._attr_entity_category = None

    def update_from_network_status(self, network_status: NetworkStatus):
        """Update sensor state."""
        self._attr_native_value = network_status.get("primaryIpAddress")


VIDEO_FORMATS = {
    "VF_1080p": "1080p",
    "VF_720p": "720p",
    "VF_480p": "480p",
    "VF_ANY": "any",
}


class BoseVideoFormatSensor(BoseBaseEntity, RestoreSensor):
    """The video format of the soundbar's HDMI output."""

    _attr_translation_key = "video_format"
    _attr_icon = "mdi:video"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(VIDEO_FORMATS.values())
    _attr_should_poll = False

    def __init__(self, speaker: BoseSpeaker) -> None:
        """Initialize the sensor."""
        BoseBaseEntity.__init__(self, speaker)

    async def async_added_to_hass(self) -> None:
        """Restore the last format the speaker reported."""
        await super().async_added_to_hass()
        if (
            self._attr_native_value is None
            and (last := await self.async_get_last_sensor_data()) is not None
            and last.native_value in self._attr_options
        ):
            self._attr_native_value = last.native_value

    def _parse_message(self, data):
        """Take the format from the notification sent when it changes."""
        if data.get("header", {}).get("resource") == "/video/format":
            self._attr_native_value = VIDEO_FORMATS.get(
                (data.get("body") or {}).get("format")
            )
            self.async_write_ha_state()

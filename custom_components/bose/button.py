"""Support for Bose buttons."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pybose.BoseResponse import Preset
from pybose.BoseSpeaker import BoseSpeaker

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import _LOGGER, DOMAIN
from .entity import BoseBaseEntity


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Bose buttons."""
    speaker: BoseSpeaker = hass.data[DOMAIN][config_entry.entry_id]["speaker"]

    presets = await _get_presets(speaker)

    entities: list[BoseBaseEntity] = [
        BosePresetbutton(speaker, config_entry, preset, presetNum)
        for presetNum, preset in presets.items()
    ]

    # Add Bluetooth pairing button if Bluetooth is supported
    if speaker.has_capability("/bluetooth/sink/pairable"):
        entities.append(BoseBluetoothPairButton(speaker, config_entry))

    entities.extend(
        await _action_buttons(
            speaker, hass.data[DOMAIN][config_entry.entry_id].get("accessories")
        )
    )

    # Add button entity with device info
    async_add_entities(
        entities,
        update_before_add=False,
    )

    def parse_message(data):
        resource = data.get("header", {}).get("resource")
        body = data.get("body", {})
        if resource == "/system/productSettings":
            presets = body.get("presets", {}).get("presets", {})

            processed_presets = []
            for entity in entities:
                # Only BosePresetbutton instances implement update_preset
                if isinstance(entity, BosePresetbutton):
                    entity.update_preset(presets.get(entity.preset_num))
                    processed_presets.append(entity.preset_num)

            for presetNum, preset in presets.items():
                if presetNum not in processed_presets:
                    entity = BosePresetbutton(speaker, config_entry, preset, presetNum)
                    entities.append(entity)
                    async_add_entities(
                        [entity],
                        update_before_add=False,
                    )

    receiver_id = speaker.attach_receiver(parse_message)
    config_entry.async_on_unload(lambda: speaker.detach_receiver(receiver_id))


async def _get_presets(speaker: BoseSpeaker) -> dict[str, Preset]:
    """Return the presets, or none if the speaker refuses its product settings."""
    try:
        settings = await speaker.get_product_settings()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Cannot read the presets", exc_info=True)
        return {}
    return (settings.get("presets") or {}).get("presets") or {}


class BosePresetbutton(BoseBaseEntity, ButtonEntity):
    """Generic accessory button for Bose speakers."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry,
        preset: Preset,
        presetNum: str,
    ) -> None:
        """Initialize the button."""

        BoseBaseEntity.__init__(self, speaker)
        self._speaker = speaker
        self._attr_name = f"Preset {presetNum}"
        self._preset = preset
        self.preset_num = presetNum
        self.config_entry = config_entry
        self._attr_icon = "mdi:folder-play"
        self.update_preset(preset)

    def update_preset(self, preset: Preset) -> None:
        """Update the preset."""
        self._preset = preset
        self._attr_name = (
            preset.get("actions")[0].get("payload").get("contentItem").get("name")
        )
        self.entity_picture = (
            preset.get("actions")[0].get("payload").get("contentItem").get("imageUrl")
        )
        self._attr_entity_picture = (
            preset.get("actions")[0].get("payload").get("contentItem").get("imageUrl")
        )
        if self.hass:
            er.async_get(self.hass).async_update_entity(self.entity_id)
            self.async_write_ha_state()

    async def async_press(self, **kwargs) -> None:
        """Press the button."""
        _LOGGER.info("Pressing button %s", self._attr_name)
        await self._speaker.request_playback_preset(
            self._preset,
            self.config_entry.data["bose_person_id"],
        )

    async def async_update(self) -> None:
        """Update the button state."""
        _LOGGER.info("Updating button %s", self._attr_name)


class BoseBluetoothPairButton(BoseBaseEntity, ButtonEntity):
    """Button to enable Bluetooth pairing mode on Bose speakers."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the Bluetooth pairing button."""
        BoseBaseEntity.__init__(self, speaker)
        self._speaker = speaker
        self.config_entry = config_entry
        self._attr_translation_key = "bluetooth_pairing"
        self._attr_icon = "mdi:bluetooth"
        self._attr_entity_category = EntityCategory.CONFIG

    async def async_press(self, **kwargs) -> None:
        """Press the button to enable Bluetooth pairing."""
        _LOGGER.info("Enabling Bluetooth pairing mode")
        try:
            await self._speaker.set_bluetooth_sink_pairable()
        except (ConnectionError, TimeoutError) as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="bluetooth_pairing_failed",
                translation_placeholders={"error": str(err)},
            ) from err


@dataclass(frozen=True, kw_only=True)
class BoseActionDescription:
    """A button that runs one speaker function."""

    key: str
    icon: str
    resource: str
    press: Callable[[BoseSpeaker], Awaitable[Any]]
    config: bool = False


TV = "TV"

SOURCE_BUTTONS = (
    BoseActionDescription(
        key="last_source",
        icon="mdi:history",
        resource="/content/selectLastSource",
        press=lambda speaker: speaker.select_last_source(),
    ),
    BoseActionDescription(
        key="last_streaming_source",
        icon="mdi:cast-audio",
        resource="/content/selectLastStreamingSource",
        press=lambda speaker: speaker.select_last_streaming_source(),
    ),
)

TV_BUTTONS = (
    BoseActionDescription(
        key="tv_power_on",
        icon="mdi:television",
        resource="/device/peripheral/power",
        press=lambda speaker: speaker.set_peripheral_power(TV, "ON"),
    ),
    BoseActionDescription(
        key="tv_power_off",
        icon="mdi:television-off",
        resource="/device/peripheral/power",
        press=lambda speaker: speaker.set_peripheral_power(TV, "OFF"),
    ),
    BoseActionDescription(
        key="tv_channel_up",
        icon="mdi:arrow-up-bold-box-outline",
        resource="/device/peripheral/channel/delta",
        press=lambda speaker: speaker.change_peripheral_channel(1),
    ),
    BoseActionDescription(
        key="tv_channel_down",
        icon="mdi:arrow-down-bold-box-outline",
        resource="/device/peripheral/channel/delta",
        press=lambda speaker: speaker.change_peripheral_channel(-1),
    ),
)

TONE_BUTTONS = {
    "rears": BoseActionDescription(
        key="test_tone_rears",
        icon="mdi:surround-sound",
        resource="/accessories/playTones",
        press=lambda speaker: speaker.play_accessory_tones(rears=True),
        config=True,
    ),
    "subs": BoseActionDescription(
        key="test_tone_subs",
        icon="mdi:speaker",
        resource="/accessories/playTones",
        press=lambda speaker: speaker.play_accessory_tones(subs=True),
        config=True,
    ),
}


async def _has_tv(speaker: BoseSpeaker) -> bool:
    """Return whether a TV is set up for the speaker to control."""
    if not speaker.has_capability("/device/configuredDevices"):
        return False
    try:
        devices = await speaker.get_configured_devices()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Cannot read the configured devices", exc_info=True)
        return False
    return any(
        device.get("id") == TV for device in devices.get("configurations") or []
    )


async def _action_buttons(
    speaker: BoseSpeaker, accessories: Any
) -> list[BoseBaseEntity]:
    """Return the action buttons the speaker supports."""
    descriptions = list(SOURCE_BUTTONS)
    if await _has_tv(speaker):
        descriptions.extend(TV_BUTTONS)
    if accessories:
        descriptions.extend(
            description
            for kind, description in TONE_BUTTONS.items()
            if accessories.get(kind)
        )
    return [
        BoseActionButton(speaker, description)
        for description in descriptions
        if speaker.has_capability(description.resource)
    ]


class BoseActionButton(BoseBaseEntity, ButtonEntity):
    """A button that runs one speaker function."""

    def __init__(
        self, speaker: BoseSpeaker, description: BoseActionDescription
    ) -> None:
        """Initialize the button."""
        BoseBaseEntity.__init__(self, speaker)
        self._description = description
        self._attr_translation_key = description.key
        self._attr_icon = description.icon
        if description.config:
            self._attr_entity_category = EntityCategory.CONFIG

    async def async_press(self, **kwargs) -> None:
        """Run the speaker function."""
        await self._description.press(self.speaker)

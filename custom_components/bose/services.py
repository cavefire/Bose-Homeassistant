"""Services that call one speaker function each."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pybose.BoseSpeaker import BoseFunctionNotSupportedException, BoseSpeaker

try:
    # Home Assistant validates service data with probatio since 2026.12, and
    # only treats its own Invalid errors as invalid input.
    import probatio as vol
except ImportError:  # older Home Assistant
    import voluptuous as vol  # type: ignore[no-redef]

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN

DEVICE = {vol.Required("device_id"): cv.string}

ADAPTIQ_ACTIONS = {
    "start": "ACTION_ENTER",
    "cancel": "ACTION_CANCEL",
    "advance": "ACTION_ADVANCE",
    "previous": "ACTION_PREVIOUS",
}
REMOTE_ACTIONS = {
    "start": "ACTION_START",
    "cancel": "ACTION_CANCEL",
    "respond": "ACTION_USER_RESPONSE",
    "send_key": "ACTION_SEND_KEY",
    "complete": "ACTION_COMPLETE",
}
TV_INPUTS = [f"HDMI{number}" for number in range(1, 7)]


@dataclass(frozen=True)
class SpeakerService:
    """A service and the speaker function it calls."""

    run: Callable[[BoseSpeaker, dict[str, Any]], Awaitable[Any]]
    fields: dict[Any, Any]
    response: SupportsResponse = SupportsResponse.NONE


async def _lightbar_animations(speaker: BoseSpeaker, _: dict[str, Any]) -> Any:
    lightbar = await speaker.get_lightbar()
    properties = lightbar.get("properties") or {}
    return {
        "current": (lightbar.get("currentValue") or {}).get("value"),
        "animations": properties.get("supportedValues", []),
        "transitions": properties.get("supportedTransitions", []),
    }


async def _group_status(speaker: BoseSpeaker, _: dict[str, Any]) -> Any:
    groups = []
    for group in await speaker.get_active_groups():
        group_id = group["activeGroupId"]
        groups.append(
            {
                "active_group_id": group_id,
                "status": await speaker.get_active_group_status(group_id),
                "this_speaker": await speaker.get_active_group_product_status(
                    group_id
                ),
            }
        )
    return {"groups": groups}


async def _connected_devices(speaker: BoseSpeaker, _: dict[str, Any]) -> Any:
    result: dict[str, Any] = {}
    for key, read in (
        ("configured", speaker.get_configured_devices),
        ("assumed_tvs", speaker.get_assumed_tvs),
        ("assumed_sources", speaker.get_assumed_sources),
    ):
        try:
            result[key] = await read()
        except BoseFunctionNotSupportedException:
            continue
    return result


async def _remote_setup(speaker: BoseSpeaker, data: dict[str, Any]) -> Any:
    if (action := data.get("action")) is None:
        return await speaker.get_remote_integration()
    return await speaker.set_remote_integration(
        REMOTE_ACTIONS[action],  # type: ignore[arg-type]
        device_type=data.get("device_type"),
        device_brand=data.get("device_brand"),
        input_route=data.get("input_route"),
        response=data.get("response"),
    )


SERVICES: dict[str, SpeakerService] = {
    "play_lightbar_animation": SpeakerService(
        lambda speaker, data: speaker.set_lightbar(
            data["animation"], data["transition"], data["repeat"]
        ),
        {
            vol.Required("animation"): cv.string,
            vol.Optional("transition", default="SMOOTH"): vol.In(
                ["SMOOTH", "IMMEDIATE"]
            ),
            vol.Optional("repeat", default=False): cv.boolean,
        },
    ),
    "stop_lightbar_animation": SpeakerService(
        lambda speaker, _: speaker.stop_lightbar(), {}
    ),
    "get_lightbar_animations": SpeakerService(
        _lightbar_animations, {}, SupportsResponse.ONLY
    ),
    "set_tv_power": SpeakerService(
        lambda speaker, data: speaker.set_peripheral_power(
            data["peripheral"], "ON" if data["power"] else "OFF"
        ),
        {
            vol.Required("power"): cv.boolean,
            vol.Optional("peripheral", default="TV"): cv.string,
        },
    ),
    "set_tv_input": SpeakerService(
        lambda speaker, data: speaker.set_device_input(data["input"]),
        {vol.Required("input"): vol.In(TV_INPUTS)},
    ),
    "set_tv_channel": SpeakerService(
        lambda speaker, data: speaker.set_peripheral_channel(data["channel"]),
        {vol.Required("channel"): cv.string},
    ),
    "change_tv_channel": SpeakerService(
        lambda speaker, data: speaker.change_peripheral_channel(data["delta"]),
        {vol.Required("delta"): vol.Coerce(int)},
    ),
    "launch_tv_app": SpeakerService(
        lambda speaker, data: speaker.launch_peripheral_app(data["app"]),
        {vol.Required("app"): cv.string},
    ),
    "set_favorite": SpeakerService(
        lambda speaker, data: speaker.set_favorite(data["favorite"]),
        {vol.Required("favorite"): cv.boolean},
    ),
    "set_rating": SpeakerService(
        lambda speaker, data: speaker.set_rating(data["rating"].upper()),
        {vol.Required("rating"): vol.In(["up", "down", "unrated"])},
    ),
    "play_test_tones": SpeakerService(
        lambda speaker, data: speaker.play_accessory_tones(
            rears=data["rears"], subs=data["subs"]
        ),
        {
            vol.Optional("rears", default=False): cv.boolean,
            vol.Optional("subs", default=False): cv.boolean,
        },
    ),
    "adaptiq": SpeakerService(
        lambda speaker, data: (
            speaker.set_adaptiq(ADAPTIQ_ACTIONS[data["action"]])  # type: ignore[arg-type]
            if data.get("action")
            else speaker.get_adaptiq()
        ),
        {vol.Optional("action"): vol.In(list(ADAPTIQ_ACTIONS))},
        SupportsResponse.OPTIONAL,
    ),
    "get_group_status": SpeakerService(_group_status, {}, SupportsResponse.ONLY),
    "get_connected_devices": SpeakerService(
        _connected_devices, {}, SupportsResponse.ONLY
    ),
    "set_up_connected_device": SpeakerService(
        lambda speaker, data: speaker.setup_device(data["device"]),
        {vol.Required("device"): dict},
        SupportsResponse.OPTIONAL,
    ),
    "configure_connected_device": SpeakerService(
        lambda speaker, data: speaker.configure_device(data["configuration"]),
        {vol.Required("configuration"): dict},
        SupportsResponse.OPTIONAL,
    ),
    "set_cable_info": SpeakerService(
        lambda speaker, data: speaker.set_device_cable_info(data["cable_info"]),
        {vol.Required("cable_info"): dict},
    ),
    "remove_connected_device": SpeakerService(
        lambda speaker, data: speaker.remove_device(data["id"]),
        {vol.Required("id"): cv.string},
    ),
    "remote_setup": SpeakerService(
        _remote_setup,
        {
            vol.Optional("action"): vol.In(list(REMOTE_ACTIONS)),
            vol.Optional("device_type"): cv.string,
            vol.Optional("device_brand"): cv.string,
            vol.Optional("input_route"): cv.string,
            vol.Optional("response"): cv.string,
        },
        SupportsResponse.OPTIONAL,
    ),
    "list_remote_brands": SpeakerService(
        lambda speaker, data: speaker.get_remote_brand_list(
            data["device_type"], data.get("filter")
        ),
        {
            vol.Required("device_type"): cv.string,
            vol.Optional("filter"): cv.string,
        },
        SupportsResponse.ONLY,
    ),
    "remote_direct_entry": SpeakerService(
        lambda speaker, data: speaker.set_remote_direct_entry(
            data["device_type"], data["brand"], data["model"]
        ),
        {
            vol.Required("device_type"): cv.string,
            vol.Required("brand"): cv.string,
            vol.Required("model"): cv.string,
        },
        SupportsResponse.OPTIONAL,
    ),
}


def register_speaker_services(
    hass: HomeAssistant, speaker_for_call: Callable[[ServiceCall], BoseSpeaker]
) -> None:
    """Register every service in SERVICES."""

    def handler(service: SpeakerService):
        async def handle(call: ServiceCall) -> ServiceResponse:
            speaker = speaker_for_call(call)
            try:
                result = await service.run(speaker, dict(call.data))
            except BoseFunctionNotSupportedException as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="function_not_supported",
                    translation_placeholders={"error": str(err)},
                ) from err
            if service.response is SupportsResponse.NONE:
                return None
            return dict(result) if isinstance(result, dict) else {"result": result}

        return handle

    for name, service in SERVICES.items():
        hass.services.register(
            DOMAIN,
            name,
            handler(service),
            schema=vol.Schema({**DEVICE, **service.fields}),
            supports_response=service.response,
        )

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

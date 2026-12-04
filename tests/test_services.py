"""Tests for the services the integration registers."""

import json
from pathlib import Path
from types import SimpleNamespace

import bose
from bose.const import DOMAIN
import pytest
import yaml

COMPONENT = Path(__file__).resolve().parent.parent / "custom_components" / "bose"
DECLARED = sorted(yaml.safe_load((COMPONENT / "services.yaml").read_text()))
STRINGS = [
    COMPONENT / "strings.json",
    *sorted((COMPONENT / "translations").glob("*.json")),
]


class FakeServices:
    """Record registered services."""

    def __init__(self) -> None:
        """Start empty."""
        self.handlers = {}

    def register(self, domain, service, handler, **kwargs) -> None:
        """Record a service."""
        assert domain == DOMAIN
        self.handlers[service] = handler


class BluetoothSpeaker:
    """Record the Bluetooth calls made on the speaker."""

    def __init__(self) -> None:
        """Start without calls."""
        self.calls = []

    async def connect_bluetooth_sink_device(self, mac_address):
        self.calls.append(("connect", mac_address))

    async def disconnect_bluetooth_sink_device(self, mac_address):
        self.calls.append(("disconnect", mac_address))

    async def remove_bluetooth_sink_device(self, mac_address):
        self.calls.append(("remove", mac_address))

    async def set_bluetooth_sink_pairable(self):
        self.calls.append(("pairable", None))


@pytest.fixture
def services(monkeypatch) -> tuple[FakeServices, BluetoothSpeaker]:
    """Set up the services for one speaker on device "device-1"."""
    speaker = BluetoothSpeaker()
    registry = SimpleNamespace(
        async_get=lambda device_id: (
            SimpleNamespace(primary_config_entry="entry-1")
            if device_id == "device-1"
            else None
        )
    )
    monkeypatch.setattr(bose.dr, "async_get", lambda hass: registry)
    hass = SimpleNamespace(
        services=FakeServices(), data={DOMAIN: {"entry-1": {"speaker": speaker}}}
    )
    assert bose.setup(hass, {})
    return hass.services, speaker


def test_every_declared_service_is_registered(services) -> None:
    """A service in services.yaml must exist, or calling it fails."""
    registered, _ = services

    assert sorted(registered.handlers) == DECLARED


@pytest.mark.parametrize(
    ("service", "data", "call"),
    [
        pytest.param(
            "connect_bluetooth_device",
            {"mac_address": "AA:BB"},
            ("connect", "AA:BB"),
            id="connect",
        ),
        pytest.param(
            "disconnect_bluetooth_device",
            {"mac_address": "AA:BB"},
            ("disconnect", "AA:BB"),
            id="disconnect",
        ),
        pytest.param(
            "remove_bluetooth_device",
            {"mac_address": "AA:BB"},
            ("remove", "AA:BB"),
            id="remove",
        ),
        pytest.param("set_bluetooth_pairable", {}, ("pairable", None), id="pairable"),
    ],
)
async def test_bluetooth_services_reach_the_speaker(
    services, service: str, data: dict, call: tuple
) -> None:
    """Each Bluetooth service calls the matching pybose function."""
    registered, speaker = services

    await registered.handlers[service](
        SimpleNamespace(data={"device_id": "device-1", **data})
    )

    assert speaker.calls == [call]


@pytest.mark.parametrize("path", STRINGS, ids=lambda path: path.name)
def test_every_service_has_strings(path: Path) -> None:
    """Every declared service has a name and description in every language."""
    strings = json.loads(path.read_text(encoding="utf-8"))["services"]

    missing = [
        service
        for service in DECLARED
        if not strings.get(service, {}).get("name")
        or not strings.get(service, {}).get("description")
    ]

    assert missing == []

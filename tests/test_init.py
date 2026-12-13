"""Tests for config entry setup helpers."""

from types import SimpleNamespace

import bose
from bose import async_migrate_unique_id, registerAccessories
from bose.const import DOMAIN
from pybose.BoseAuth import BoseAuth
from pybose.BoseSpeaker import BoseRequestException
import pytest

from homeassistant.exceptions import ConfigEntryAuthFailed


class FakeConfigEntries:
    """Just enough of hass.config_entries for the migration."""

    def __init__(self, entries) -> None:
        """Hold the entries."""
        self.entries = entries
        self.updates = []

    def async_entry_for_domain_unique_id(self, domain, unique_id):
        """Find the entry owning a unique id."""
        for entry in self.entries:
            if entry.unique_id == unique_id:
                return entry
        return None

    def async_update_entry(self, entry, **changes):
        """Record the update."""
        self.updates.append((entry.entry_id, changes))
        for key, value in changes.items():
            setattr(entry, key, value)
        return True


def _entry(entry_id, guid, unique_id=None):
    return SimpleNamespace(
        entry_id=entry_id, title=entry_id, unique_id=unique_id, data={"guid": guid}
    )


def _hass(*entries):
    return SimpleNamespace(config_entries=FakeConfigEntries(list(entries)))


def test_legacy_entry_gets_its_guid_as_unique_id():
    """Entries from before 1.2.3 are recognised by discovery afterwards (issue #94)."""
    legacy = _entry("old", "guid-1")
    hass = _hass(legacy)

    async_migrate_unique_id(hass, legacy)

    assert hass.config_entries.updates == [("old", {"unique_id": "guid-1"})]


def test_entry_with_unique_id_is_left_alone():
    """Nothing to do for entries created by newer versions."""
    entry = _entry("new", "guid-1", unique_id="guid-1")
    hass = _hass(entry)

    async_migrate_unique_id(hass, entry)

    assert hass.config_entries.updates == []


def test_duplicate_legacy_entry_is_not_given_the_same_unique_id():
    """Two entries for one speaker must not both claim its unique id."""
    keeper = _entry("keeper", "guid-1", unique_id="guid-1")
    duplicate = _entry("dup", "guid-1")
    hass = _hass(keeper, duplicate)

    async_migrate_unique_id(hass, duplicate)

    assert hass.config_entries.updates == []


def test_domain_is_used_for_the_lookup():
    """Sanity check the helper looks in our own domain."""
    assert DOMAIN == "bose"


class FakeDeviceRegistry:
    """Just enough of the device registry for registering accessories."""

    def __init__(self) -> None:
        """Start empty."""
        self.created = []
        self.updates = []
        self.devices = {}

    def async_get_or_create(self, **kwargs):
        """Create or return an accessory device."""
        self.created.append(kwargs)
        serial = next(iter(kwargs["identifiers"]))[1]
        return self.devices.setdefault(
            serial, SimpleNamespace(id=f"device-{serial}", via_device_id=None)
        )

    def async_update_device(self, device_id, **changes):
        """Record the update."""
        self.updates.append((device_id, changes))
        for device in self.devices.values():
            if device.id == device_id:
                device.via_device_id = changes["via_device_id"]


ACCESSORIES = {
    "subs": [{"serialnum": "SUB1", "type": "BASS_MODULE_700", "version": "1"}],
    "rears": [{"serialnum": "REAR1", "type": "SURROUND_SPEAKERS", "version": "1"}],
}


async def _register(monkeypatch, registry):
    monkeypatch.setattr(bose.dr, "async_get", lambda hass: registry)
    entry = SimpleNamespace(entry_id="e1", data={"guid": "guid-1"})
    await registerAccessories(SimpleNamespace(), entry, ACCESSORIES, "speaker-device")


async def test_accessories_are_linked_to_the_speaker(monkeypatch):
    """Accessories are linked without the deprecated via_device (issue #108)."""
    registry = FakeDeviceRegistry()

    await _register(monkeypatch, registry)

    assert [next(iter(c["identifiers"])) for c in registry.created] == [
        (DOMAIN, "SUB1"),
        (DOMAIN, "REAR1"),
    ]
    assert all("via_device" not in c for c in registry.created)
    assert registry.updates == [
        ("device-SUB1", {"via_device_id": "speaker-device"}),
        ("device-REAR1", {"via_device_id": "speaker-device"}),
    ]


async def test_accessories_already_linked_are_not_updated(monkeypatch):
    """Registering again does not rewrite an existing link."""
    registry = FakeDeviceRegistry()

    await _register(monkeypatch, registry)
    registry.updates.clear()
    await _register(monkeypatch, registry)

    assert registry.updates == []


class FailingConnectSpeaker:
    """A speaker whose connect() fails after the websocket was opened."""

    instances: list = []

    def __init__(self, **kwargs) -> None:
        """Record construction."""
        self.disconnected = False
        FailingConnectSpeaker.instances.append(self)

    async def connect(self) -> None:
        """Fail like an expired token does after the socket is open."""
        raise ValueError("'GET /system/capabilities' returned 401")

    async def disconnect(self) -> None:
        """Remember the connection was closed."""
        self.disconnected = True


async def test_failed_connect_closes_the_connection(monkeypatch):
    """A connect that fails half way must not leave the websocket open (#125)."""
    FailingConnectSpeaker.instances.clear()
    monkeypatch.setattr(bose, "BoseSpeaker", FailingConnectSpeaker)
    entry = SimpleNamespace(data={"ip": "1.2.3.4"})

    assert await bose.connect_to_bose(None, entry, BoseAuth()) is None
    assert FailingConnectSpeaker.instances[0].disconnected


class RejectingSpeaker(FailingConnectSpeaker):
    """A speaker that rejects the token it was given."""

    async def connect(self) -> None:
        """Reject the token like a speaker that needs the Bose cloud."""
        raise BoseRequestException("GET", "/system/capabilities", {}, 401, 401, "x")


async def test_rejected_empty_token_asks_for_the_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local entry whose speaker stops accepting an empty token asks for the account."""
    FailingConnectSpeaker.instances.clear()
    monkeypatch.setattr(bose, "BoseSpeaker", RejectingSpeaker)
    entry = SimpleNamespace(data={"ip": "1.2.3.4"})

    with pytest.raises(ConfigEntryAuthFailed):
        await bose.connect_to_bose(None, entry, BoseAuth(use_empty_token=True))
    assert FailingConnectSpeaker.instances[0].disconnected


async def test_rejected_static_token_is_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A rejected static token is retried, since no account could replace it."""
    monkeypatch.setattr(bose, "BoseSpeaker", RejectingSpeaker)
    entry = SimpleNamespace(data={"ip": "1.2.3.4", "static_token": True})

    assert await bose.connect_to_bose(None, entry, BoseAuth()) is None
    assert "rejected the static token" in caplog.text


async def test_rejected_cloud_token_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejected cloud token is left to the token refresh, as before."""
    monkeypatch.setattr(bose, "BoseSpeaker", RejectingSpeaker)
    entry = SimpleNamespace(data={"ip": "1.2.3.4"})

    assert await bose.connect_to_bose(None, entry, BoseAuth()) is None


class StopMonitor(BaseException):
    """Ends the reconnection monitor's endless loop in a test."""


async def test_reconnection_tries_the_stored_address(monkeypatch):
    """Without an mDNS answer the monitor still tries the address it has (#125)."""
    entry = SimpleNamespace(entry_id="e1", data={"guid": "guid-1", "ip": "10.0.0.5"})
    speaker = SimpleNamespace(is_connected=lambda: False)
    hass = SimpleNamespace(
        data={DOMAIN: {"e1": {"speaker": speaker}}},
        config_entries=SimpleNamespace(async_get_entry=lambda entry_id: entry),
    )
    tried = []
    sleeps = []

    async def no_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 2:
            raise StopMonitor

    async def nothing_found(hass):
        return []

    async def records_connect(hass, entry, auth):
        tried.append(entry.data["ip"])
        raise StopMonitor

    monkeypatch.setattr(bose.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(bose.config_flow, "Discover_Bose_Devices", nothing_found)
    monkeypatch.setattr(bose, "connect_to_bose", records_connect)

    with pytest.raises(StopMonitor):
        await bose.reconnection_monitor(hass, entry, None)

    assert tried == ["10.0.0.5"]

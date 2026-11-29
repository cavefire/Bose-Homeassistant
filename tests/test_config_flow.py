"""Tests for the Bose config flow."""

import asyncio

from bose import config_flow
from bose.config_flow import async_fetch_speaker_info
import pytest


class FakeFlowSpeaker:
    """A speaker as the config flow sees it."""

    instances: list = []
    # Whether the speaker answers at all; False mimics one that stays quiet.
    answers = True

    def __init__(self, bose_auth=None, host=None, **kwargs) -> None:
        """Record construction."""
        self.host = host
        self.disconnected = False
        FakeFlowSpeaker.instances.append(self)

    async def connect(self) -> None:
        """Connect, or hang forever like pybose does when the speaker stays quiet."""
        if not self.answers:
            await asyncio.Event().wait()

    async def get_system_info(self) -> dict:
        """Return the identity."""
        return {"name": "Kitchen", "serialNumber": "S1"}

    def get_device_id(self) -> str:
        """Return the guid."""
        return "guid-1"

    async def disconnect(self) -> None:
        """Remember the connection was closed."""
        self.disconnected = True


@pytest.fixture(autouse=True)
def _fake_speaker(monkeypatch):
    FakeFlowSpeaker.instances.clear()
    monkeypatch.setattr(config_flow, "BoseSpeaker", FakeFlowSpeaker)


async def test_fetch_speaker_info_returns_identity_and_disconnects():
    """The flow reads guid and system info, then lets go of the speaker."""
    guid, info = await async_fetch_speaker_info(None, "1.2.3.4")

    assert (guid, info["name"]) == ("guid-1", "Kitchen")
    assert FakeFlowSpeaker.instances[0].disconnected


async def test_fetch_speaker_info_gives_up_on_a_silent_speaker(monkeypatch):
    """A speaker that never answers must not hang the flow forever (issue #94)."""
    monkeypatch.setattr(config_flow, "CONNECT_TIMEOUT", 0.01)
    monkeypatch.setattr(FakeFlowSpeaker, "answers", False)

    async with asyncio.timeout(5):
        with pytest.raises(TimeoutError):
            await async_fetch_speaker_info(None, "1.2.3.4")

    assert FakeFlowSpeaker.instances[0].disconnected


class FakeConfigEntries:
    """The parts of hass.config_entries the options flow uses."""

    def __init__(self, entry) -> None:
        """Hold one entry."""
        self.entry = entry

    def async_get_known_entry(self, entry_id):
        """Return the entry."""
        assert entry_id == self.entry.entry_id
        return self.entry

    def async_update_entry(self, entry, options):
        """Store options and report whether they changed, like Home Assistant."""
        changed = entry.options != options
        entry.options = options
        return changed


@pytest.mark.parametrize(
    ("new_options", "signals"),
    [
        pytest.param({"rename_TV": "Fernseher"}, 1, id="changed"),
        pytest.param({}, 0, id="unchanged"),
    ],
)
async def test_saving_options_notifies_the_media_player(
    monkeypatch, new_options: dict, signals: int
):
    """Saved option changes are announced with a signal instead of an update listener."""
    from types import SimpleNamespace

    from bose.const import SIGNAL_OPTIONS_UPDATED

    sent = []
    monkeypatch.setattr(
        config_flow, "async_dispatcher_send", lambda hass, signal: sent.append(signal)
    )
    entry = SimpleNamespace(entry_id="entry-1", options={})
    flow = config_flow.BoseOptionsFlowHandler(entry)
    flow.hass = SimpleNamespace(config_entries=FakeConfigEntries(entry))
    flow.handler = "entry-1"

    flow._async_save_options(new_options)  # noqa: SLF001

    assert entry.options == new_options
    assert sent == [SIGNAL_OPTIONS_UPDATED.format("entry-1")] * signals


class FakeBrowser:
    """A zeroconf ServiceBrowser that remembers whether it was cancelled."""

    instances: list = []

    def __init__(self, zeroconf, service_type, handlers) -> None:
        """Start browsing."""
        self.cancelled = False
        FakeBrowser.instances.append(self)

    def cancel(self) -> None:
        """Stop browsing."""
        self.cancelled = True


async def test_discovery_stops_its_browser(monkeypatch):
    """Every discovery cancels its browser instead of leaking its thread (#123)."""
    FakeBrowser.instances.clear()
    monkeypatch.setattr(config_flow, "ServiceBrowser", FakeBrowser)
    monkeypatch.setattr(config_flow.time, "sleep", lambda seconds: None)

    async def shared_zeroconf(hass):
        return object()

    monkeypatch.setattr(
        config_flow.homeassistant.components.zeroconf,
        "async_get_instance",
        shared_zeroconf,
    )

    class Hass:
        async def async_add_executor_job(self, func, *args):
            return func(*args)

    for _ in range(3):
        assert await config_flow.Discover_Bose_Devices(Hass()) == []

    assert [b.cancelled for b in FakeBrowser.instances] == [True, True, True]


@pytest.mark.parametrize(
    ("error", "form_error", "reason"),
    [
        pytest.param(
            ValueError(
                "Azure AD B2C login failed: Bose rejected the password: "
                "Your password is incorrect."
            ),
            "login_failed",
            "Azure AD B2C login failed: Bose rejected the password: "
            "Your password is incorrect.",
            id="reason_given",
        ),
        pytest.param(
            ValueError("No account found for user@example.com"),
            "login_failed",
            "No account found for <email>",
            id="email_removed",
        ),
        pytest.param(ValueError(""), "auth_failed", None, id="no_reason"),
    ],
)
def test_failed_login_explains_why(monkeypatch, error, form_error, reason):
    """The form shows why signing in failed (issues #126, #131)."""

    class FailingAuth:
        def getControlToken(self, email, password, forceNew=False):
            raise error

    monkeypatch.setattr(config_flow, "BoseAuth", FailingAuth)
    flow = config_flow.BoseConfigFlow()

    assert flow._login("user@example.com", "secret") is None  # noqa: SLF001
    assert flow._login_failure_reason == reason  # noqa: SLF001
    assert flow._login_error() == form_error  # noqa: SLF001

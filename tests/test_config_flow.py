"""Tests for the Bose config flow."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any

from bose import config_flow
from bose.config_flow import (
    async_fetch_speaker_info,
    async_probe_local_control,
    parse_static_token,
)
from bose.const import (
    CONF_ANALYTICS,
    CONF_CHROMECAST_AUTO_ENABLE,
    CONF_LOCAL_CONTROL,
    CONF_STATIC_TOKEN,
)
import jwt
from pybose.BoseSpeaker import BoseRequestException
import pytest


class FakeFlowSpeaker:
    """A speaker as the config flow sees it."""

    instances: list = []
    # Whether the speaker answers at all; False mimics one that stays quiet.
    answers = True
    # Raised by connect(), e.g. the speaker rejecting an empty token.
    connect_error: Exception | None = None
    # Raised by connect() of the speaker at the given address.
    connect_errors: dict[str, Exception] = {}

    def __init__(self, bose_auth=None, host=None, **kwargs) -> None:
        """Record construction."""
        self.bose_auth = bose_auth
        self.host = host
        self.disconnected = False
        FakeFlowSpeaker.instances.append(self)

    async def connect(self) -> None:
        """Connect, or hang forever like pybose does when the speaker stays quiet."""
        if not self.answers:
            await asyncio.Event().wait()
        if self.connect_error is not None:
            raise self.connect_error
        if self.host in self.connect_errors:
            raise self.connect_errors[self.host]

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


def _rejected(status: int) -> BoseRequestException:
    return BoseRequestException(
        "GET", "/system/capabilities", {}, status, status, "rejected"
    )


async def test_probe_local_control_returns_the_identity() -> None:
    """A speaker accepting an empty token is reached without a Bose account."""
    assert await async_probe_local_control("1.2.3.4") == (
        "guid-1",
        {"name": "Kitchen", "serialNumber": "S1"},
    )
    assert FakeFlowSpeaker.instances[0].bose_auth.uses_empty_token


@pytest.mark.parametrize("status", [401, 403])
async def test_probe_local_control_detects_a_required_account(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """A speaker rejecting the empty token needs the Bose account."""
    monkeypatch.setattr(FakeFlowSpeaker, "connect_error", _rejected(status))

    assert await async_probe_local_control("1.2.3.4") is None


async def test_probe_local_control_raises_other_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Other failures are not mistaken for a required account."""
    monkeypatch.setattr(FakeFlowSpeaker, "connect_error", _rejected(500))

    with pytest.raises(BoseRequestException):
        await async_probe_local_control("1.2.3.4")


class FlowHass:
    """Just enough of hass for the config flow steps."""

    config = SimpleNamespace(language="en")

    async def async_add_executor_job(self, func, *args):
        """Run the job inline."""
        return func(*args)


def _flow(
    monkeypatch: pytest.MonkeyPatch,
    discovered: list[dict[str, str]] | None = None,
    configured_guids: tuple[str, ...] = (),
) -> config_flow.BoseConfigFlow:
    """Return a flow whose results are plain dicts."""
    flow = config_flow.BoseConfigFlow()
    flow.hass = FlowHass()
    flow.context = {}

    async def discover(hass: FlowHass) -> list[dict[str, str]]:
        return (
            discovered
            if discovered is not None
            else [{"ip": "1.2.3.4", "guid": "guid-1"}]
        )

    def current_entries(include_ignore: bool = True) -> list[SimpleNamespace]:
        return [SimpleNamespace(data={"guid": guid}) for guid in configured_guids]

    monkeypatch.setattr(config_flow, "Discover_Bose_Devices", discover)
    monkeypatch.setattr(flow, "_async_current_entries", current_entries)

    async def set_unique_id(unique_id: str) -> None:
        return None

    def show_form(**kwargs: Any) -> dict[str, Any]:
        return {"type": "form", **kwargs}

    def show_menu(**kwargs: Any) -> dict[str, Any]:
        return {"type": "menu", **kwargs}

    def create_entry(**kwargs: Any) -> dict[str, Any]:
        return {"type": "create_entry", **kwargs}

    def abort(**kwargs: Any) -> dict[str, Any]:
        return {"type": "abort", **kwargs}

    def login(email: str, password: str) -> None:
        raise AssertionError("signed in to the Bose cloud")

    monkeypatch.setattr(flow, "async_set_unique_id", set_unique_id)
    monkeypatch.setattr(flow, "_abort_if_unique_id_configured", lambda **kwargs: None)
    monkeypatch.setattr(flow, "_entry_for_guid", lambda guid: None)
    monkeypatch.setattr(flow, "async_show_form", show_form)
    monkeypatch.setattr(flow, "async_show_menu", show_menu)
    monkeypatch.setattr(flow, "async_create_entry", create_entry)
    monkeypatch.setattr(flow, "async_abort", abort)

    async def no_translations(*args: Any, **kwargs: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(flow, "_login", login)
    monkeypatch.setattr(flow, "_set_confirm_only", lambda: None)
    monkeypatch.setattr(
        config_flow.translation_helper, "async_get_translations", no_translations
    )
    return flow


LOCAL_ENTRY_DATA = {
    CONF_LOCAL_CONTROL: True,
    "ip": "1.2.3.4",
    "guid": "guid-1",
    "serial": "S1",
    "name": "Kitchen",
}


async def test_user_lists_speakers_by_whether_they_need_an_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovered speakers are probed and listed in two groups."""
    monkeypatch.setattr(
        FakeFlowSpeaker,
        "connect_errors",
        {"10.0.0.2": _rejected(401), "10.0.0.3": OSError("unreachable")},
    )
    flow = _flow(
        monkeypatch,
        discovered=[
            {"ip": "10.0.0.1", "guid": "guid-local"},
            {"ip": "10.0.0.2", "guid": "guid-cloud"},
            {"ip": "10.0.0.3", "guid": "guid-offline"},
            {"ip": "10.0.0.4", "guid": "guid-configured"},
        ],
        configured_guids=("guid-configured",),
    )

    result = await flow.async_step_user()

    assert (result["type"], result["step_id"]) == ("form", "user")
    assert result["description_placeholders"] == {
        "local_speakers": "- Kitchen (10.0.0.1)",
        "cloud_speakers": "- 10.0.0.2",
    }
    options = result["data_schema"].schema["device"].config["options"]
    assert options == [
        {"value": "10.0.0.1", "label": "Kitchen (10.0.0.1) · no account needed"},
        {"value": "10.0.0.2", "label": "10.0.0.2 · Bose account required"},
        {"value": "manual", "label": "Enter IP address manually"},
    ]
    assert sorted(speaker.host for speaker in FakeFlowSpeaker.instances) == [
        "10.0.0.1",
        "10.0.0.2",
        "10.0.0.3",
    ]


async def test_user_without_speakers_offers_the_manual_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without discovered speakers both groups say so and only manual entry is left."""
    flow = _flow(monkeypatch, discovered=[])

    result = await flow.async_step_user()

    assert result["description_placeholders"] == {
        "local_speakers": "None found",
        "cloud_speakers": "None found",
    }
    assert [
        option["value"]
        for option in result["data_schema"].schema["device"].config["options"]
    ] == ["manual"]


async def test_user_picks_a_speaker_without_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking a speaker accepting an empty token creates its entry right away."""
    flow = _flow(monkeypatch)
    await flow.async_step_user()

    result = await flow.async_step_user({"device": "1.2.3.4"})

    assert (result["type"], result["step_id"]) == ("menu", "analytics")

    result = await flow.async_step_analytics_disagree()

    assert result["type"] == "create_entry"
    assert result["data"] == LOCAL_ENTRY_DATA


@pytest.mark.parametrize(
    ("step", "enabled"),
    [("async_step_analytics_agree", True), ("async_step_analytics_disagree", False)],
)
async def test_setup_asks_for_analytics_consent(
    monkeypatch: pytest.MonkeyPatch, step: str, enabled: bool
) -> None:
    """The last setup step asks for analytics consent and stores the answer."""
    flow = _flow(monkeypatch)
    await flow.async_step_user()

    result = await flow.async_step_user({"device": "1.2.3.4"})

    assert (result["type"], result["step_id"]) == ("menu", "analytics")
    assert result["menu_options"] == ["analytics_agree", "analytics_disagree"]
    assert result["description_placeholders"] == {
        "name": "Kitchen",
        **config_flow.ANALYTICS_PLACEHOLDERS,
    }

    result = await getattr(flow, step)()

    assert result["type"] == "create_entry"
    assert result["data"] == LOCAL_ENTRY_DATA
    assert result["options"] == {
        CONF_CHROMECAST_AUTO_ENABLE: True,
        CONF_ANALYTICS: enabled,
    }


async def test_user_picks_a_speaker_needing_an_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking a speaker that rejected the empty token offers the account or a static token."""
    monkeypatch.setattr(FakeFlowSpeaker, "connect_error", _rejected(401))
    flow = _flow(monkeypatch)
    await flow.async_step_user()

    result = await flow.async_step_user({"device": "1.2.3.4"})

    assert (result["type"], result["step_id"]) == ("menu", "auth_method")
    assert result["menu_options"] == ["account", "static_token_method"]
    assert result["description_placeholders"] == {"ip": "1.2.3.4"}

    result = await flow.async_step_account()

    assert (result["type"], result["step_id"]) == ("form", "account")
    assert result["description_placeholders"]["ip"] == "1.2.3.4"


async def test_manual_address_creates_a_local_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An address entered by hand is probed with an empty token too."""
    flow = _flow(monkeypatch, discovered=[])

    result = await flow.async_step_user({"device": "manual"})
    assert (result["type"], result["step_id"]) == ("form", "manual_ip")

    result = await flow.async_step_manual_ip({"manual_ip": "1.2.3.4"})

    assert (result["type"], result["step_id"]) == ("menu", "analytics")

    result = await flow.async_step_analytics_disagree()

    assert result["type"] == "create_entry"
    assert result["data"] == LOCAL_ENTRY_DATA


async def test_manual_address_asks_for_the_account_when_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A speaker entered by hand that rejects the empty token offers the account or a static token."""
    monkeypatch.setattr(FakeFlowSpeaker, "connect_error", _rejected(401))
    flow = _flow(monkeypatch, discovered=[])

    result = await flow.async_step_manual_ip({"manual_ip": "1.2.3.4"})

    assert (result["type"], result["step_id"]) == ("menu", "auth_method")
    assert result["menu_options"] == ["account", "static_token_method"]


async def test_manual_address_aborts_when_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreachable speaker is not mistaken for one that needs the account."""
    monkeypatch.setattr(FakeFlowSpeaker, "connect_error", OSError("unreachable"))
    flow = _flow(monkeypatch, discovered=[])

    result = await flow.async_step_manual_ip({"manual_ip": "1.2.3.4"})

    assert result == {"type": "abort", "reason": "connect_failed"}


def _zeroconf_info() -> SimpleNamespace:
    return SimpleNamespace(
        host="1.2.3.4",
        name="Kitchen._bose-passport._tcp.local.",
        properties={"GUID": "guid-1"},
    )


def _set_reachable(monkeypatch: pytest.MonkeyPatch, reachable: bool) -> None:
    async def is_reachable(ip: str) -> bool:
        return reachable

    monkeypatch.setattr(config_flow, "async_is_reachable", is_reachable)


async def test_zeroconf_explains_an_unreachable_speaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No account is asked for if the speaker accepts no connection (issue #152)."""
    monkeypatch.setattr(FakeFlowSpeaker, "connect_error", TimeoutError())
    _set_reachable(monkeypatch, False)
    flow = _flow(monkeypatch)

    result = await flow.async_step_zeroconf(_zeroconf_info())
    assert (result["type"], result["step_id"]) == ("form", "zeroconf_unreachable")
    assert result["errors"] == {}

    result = await flow.async_step_zeroconf_unreachable({})
    assert result["step_id"] == "zeroconf_unreachable"
    assert result["errors"] == {"base": "cannot_connect"}

    # The network was fixed in the meantime.
    monkeypatch.setattr(FakeFlowSpeaker, "connect_error", None)
    result = await flow.async_step_zeroconf_unreachable({})
    assert (result["type"], result["step_id"]) == ("form", "zeroconf_confirm_local")


async def test_is_reachable_needs_an_open_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """Accepting the connection is enough, nothing is sent."""
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(config_flow, "SPEAKER_PORT", port)

    assert await config_flow.async_is_reachable("127.0.0.1")

    server.close()
    await server.wait_closed()
    assert not await config_flow.async_is_reachable("127.0.0.1")


async def test_zeroconf_offers_a_local_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    """A discovered speaker accepting an empty token only needs a confirmation."""
    flow = _flow(monkeypatch)

    result = await flow.async_step_zeroconf(_zeroconf_info())
    assert (result["type"], result["step_id"]) == ("form", "zeroconf_confirm_local")

    result = await flow.async_step_zeroconf_confirm_local({})

    assert (result["type"], result["step_id"]) == ("menu", "analytics")

    result = await flow.async_step_analytics_disagree()

    assert result["type"] == "create_entry"
    assert result["data"] == LOCAL_ENTRY_DATA


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(_rejected(401), id="account_required"),
        pytest.param(TimeoutError(), id="connected_but_silent"),
    ],
)
async def test_zeroconf_asks_for_the_account(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Without local control the discovered speaker offers the account or a static token."""
    monkeypatch.setattr(FakeFlowSpeaker, "connect_error", error)
    _set_reachable(monkeypatch, True)
    flow = _flow(monkeypatch)

    result = await flow.async_step_zeroconf(_zeroconf_info())

    assert (result["type"], result["step_id"]) == ("menu", "auth_method")
    assert result["menu_options"] == ["zeroconf_confirm", "static_token_method"]
    assert result["description_placeholders"] == {"ip": "1.2.3.4"}

    result = await flow.async_step_zeroconf_confirm()

    assert (result["type"], result["step_id"]) == ("form", "zeroconf_confirm")


# 2023-11-14 22:13:20 UTC to 2023-11-15 22:13:20 UTC: long expired, which must not matter.
TOKEN_IAT = 1700000000
TOKEN_EXP = 1700086400
STATIC_TOKEN = jwt.encode(
    {"iat": TOKEN_IAT, "exp": TOKEN_EXP}, "key", algorithm="HS256"
)
STATIC_TOKEN_JSON = json.dumps(
    {
        "access_token": STATIC_TOKEN,
        "refresh_token": "refresh",
        "bose_person_id": "person-1",
    }
)


async def _static_token_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> config_flow.BoseConfigFlow:
    """Return a flow that offers the static token for the speaker at 1.2.3.4."""
    monkeypatch.setattr(FakeFlowSpeaker, "connect_error", _rejected(401))
    flow = _flow(monkeypatch, discovered=[])
    result = await flow.async_step_manual_ip({"manual_ip": "1.2.3.4"})
    assert result["menu_options"] == ["account", "static_token_method"]
    monkeypatch.setattr(FakeFlowSpeaker, "connect_error", None)
    FakeFlowSpeaker.instances.clear()
    return flow


async def test_static_token_creates_the_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A static token is used as it is and its validity is shown once set up."""
    flow = await _static_token_flow(monkeypatch)

    result = await flow.async_step_static_token()
    assert (result["type"], result["step_id"]) == ("form", "static_token")

    result = await flow.async_step_static_token({CONF_STATIC_TOKEN: STATIC_TOKEN_JSON})

    assert (result["type"], result["step_id"]) == ("menu", "analytics")

    result = await flow.async_step_analytics_disagree()

    assert result["type"] == "create_entry"
    assert result["data"] == {
        CONF_STATIC_TOKEN: True,
        "ip": "1.2.3.4",
        "guid": "guid-1",
        "serial": "S1",
        "name": "Kitchen",
        "access_token": STATIC_TOKEN,
        "bose_person_id": "person-1",
    }
    assert result["options"] == {
        CONF_CHROMECAST_AUTO_ENABLE: True,
        CONF_ANALYTICS: False,
    }
    assert result["description"] == "static_token"
    assert result["description_placeholders"] == {
        "valid_from": "2023-11-14 22:13:20 UTC",
        "valid_until": "2023-11-15 22:13:20 UTC",
    }
    auth = FakeFlowSpeaker.instances[0].bose_auth
    assert auth.getCachedToken()["access_token"] == STATIC_TOKEN


@pytest.mark.parametrize(
    ("claims", "extra", "valid_from", "person_id"),
    [
        pytest.param({"iat": TOKEN_IAT}, {}, "2023-11-14 22:13:20", "", id="iat"),
        pytest.param(
            {"iat": TOKEN_IAT, "nbf": TOKEN_IAT + 60},
            {},
            "2023-11-14 22:14:20",
            "",
            id="nbf_before_iat",
        ),
        pytest.param({}, {}, None, "", id="no_start"),
        pytest.param(
            {}, {"bosePersonID": "person-2"}, None, "person-2", id="api_person_key"
        ),
    ],
)
def test_parse_static_token(
    claims: dict[str, int],
    extra: dict[str, str],
    valid_from: str | None,
    person_id: str,
) -> None:
    """The validity starts at nbf, else iat, and both person id spellings are read."""
    access_token = jwt.encode({**claims, "exp": TOKEN_EXP}, "key", algorithm="HS256")

    token = parse_static_token(json.dumps({"access_token": access_token, **extra}))

    assert token.access_token == access_token
    assert token.bose_person_id == person_id
    assert (
        token.valid_from.strftime("%Y-%m-%d %H:%M:%S") if token.valid_from else None
    ) == valid_from
    assert token.valid_until.timestamp() == TOKEN_EXP


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("not json", id="not_json"),
        pytest.param("[]", id="not_an_object"),
        pytest.param('{"refresh_token": "refresh"}', id="no_access_token"),
        pytest.param('{"access_token": "abc"}', id="not_a_jwt"),
        pytest.param(
            json.dumps({"access_token": jwt.encode({"iat": 1}, "key")}), id="no_expiry"
        ),
    ],
)
async def test_static_token_rejects_invalid_json(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Input that is no usable token is refused before contacting the speaker."""
    flow = await _static_token_flow(monkeypatch)

    result = await flow.async_step_static_token({CONF_STATIC_TOKEN: text})

    assert (result["type"], result["step_id"]) == ("form", "static_token")
    assert result["errors"] == {"base": "invalid_token"}
    assert FakeFlowSpeaker.instances == []


@pytest.mark.parametrize(
    ("error", "form_error"),
    [
        pytest.param(_rejected(401), "token_rejected", id="rejected"),
        pytest.param(OSError("unreachable"), "cannot_connect", id="unreachable"),
    ],
)
async def test_static_token_reports_speaker_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception, form_error: str
) -> None:
    """A speaker rejecting the token is told apart from one that cannot be reached."""
    flow = await _static_token_flow(monkeypatch)
    monkeypatch.setattr(FakeFlowSpeaker, "connect_error", error)

    result = await flow.async_step_static_token({CONF_STATIC_TOKEN: STATIC_TOKEN_JSON})

    assert (result["type"], result["step_id"]) == ("form", "static_token")
    assert result["errors"] == {"base": form_error}


async def test_static_token_method_offers_both_ways(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The static token is either pasted or obtained by signing in once."""
    flow = await _static_token_flow(monkeypatch)

    result = await flow.async_step_static_token_method()

    assert (result["type"], result["step_id"]) == ("menu", "static_token_method")
    assert result["menu_options"] == ["static_token", "static_token_login"]
    assert result["description_placeholders"] == {
        "help_url": "https://github.com/cavefire/pybose/wiki/Using-a-static-token-to-stop-the-cloud-need"
    }


async def test_static_token_login_shows_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signing in once shows the token and stores neither account nor refresh token."""
    flow = await _static_token_flow(monkeypatch)

    def login(email: str, password: str) -> dict[str, str]:
        return {
            "access_token": STATIC_TOKEN,
            "refresh_token": "refresh",
            "bose_person_id": "person-1",
        }

    monkeypatch.setattr(flow, "_login", login)

    result = await flow.async_step_static_token_login(
        {"mail": "user@example.com", "password": "secret"}
    )

    assert (result["type"], result["step_id"]) == ("form", "static_token_obtained")
    placeholders = result["description_placeholders"]
    assert placeholders["valid_from"] == "2023-11-14 22:13:20 UTC"
    assert placeholders["valid_until"] == "2023-11-15 22:13:20 UTC"
    # The shown token can be pasted into the static token step later.
    shown = parse_static_token(placeholders["token_json"])
    assert (shown.access_token, shown.bose_person_id) == (STATIC_TOKEN, "person-1")

    result = await flow.async_step_static_token_obtained({})

    assert (result["type"], result["step_id"]) == ("menu", "analytics")

    result = await flow.async_step_analytics_disagree()

    assert result["type"] == "create_entry"
    assert result["data"] == {
        CONF_STATIC_TOKEN: True,
        "ip": "1.2.3.4",
        "guid": "guid-1",
        "serial": "S1",
        "name": "Kitchen",
        "access_token": STATIC_TOKEN,
        "bose_person_id": "person-1",
    }
    assert result["description"] == "static_token"


async def test_static_token_login_reports_a_failed_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed sign-in says why and does not contact the speaker."""

    class FailingAuth:
        def getControlToken(self, email, password, forceNew=False):
            raise ValueError("Wrong password")

    flow = await _static_token_flow(monkeypatch)
    # Sign in for real, against a Bose cloud that rejects the password.
    monkeypatch.delattr(flow, "_login")
    monkeypatch.setattr(config_flow, "BoseAuth", FailingAuth)

    result = await flow.async_step_static_token_login(
        {"mail": "user@example.com", "password": "wrong"}
    )

    assert (result["type"], result["step_id"]) == ("form", "static_token_login")
    assert result["errors"] == {"base": "login_failed"}
    assert result["description_placeholders"] == {
        "ip": "1.2.3.4",
        "reason": "Wrong password",
    }
    assert FakeFlowSpeaker.instances == []

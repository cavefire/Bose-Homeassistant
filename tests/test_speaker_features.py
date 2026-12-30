"""Tests for the entities and services built on newer pybose functions."""

from types import SimpleNamespace
from typing import Any

from bose import services as bose_services
from bose.button import TV_BUTTONS, _action_buttons
from bose.const import DOMAIN
from bose.media_player import BoseMediaPlayer
from bose.number import BoseHpdDelayNumber
from bose.select import BoseMountOrientationSelect, BoseUpmixerSelect
from bose.sensor import BoseVideoFormatSensor
from bose.switch import BosePhysicalAddressSwitch
from bose.update import BoseUpdateEntity
from pybose.BoseSpeaker import BoseFunctionNotSupportedException
import pytest

from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError

from .conftest import FakeHass, FakeSpeaker


class RecordingSpeaker(FakeSpeaker):
    """A fake speaker that records every pybose function called on it."""

    def __init__(self, capabilities=(), answers: dict[str, Any] | None = None):
        """Answer the functions named in answers, record the rest."""
        super().__init__(capabilities)
        self.calls: list[tuple[str, tuple, dict]] = []
        self.answers = answers or {}

    def __getattr__(self, name: str):
        """Record a call of any function the fake does not define itself."""
        if name.startswith("_"):
            raise AttributeError(name)

        async def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            answer = self.answers.get(name, {})
            if isinstance(answer, Exception):
                raise answer
            return answer(*args) if callable(answer) else answer

        return call


class Services:
    """Record the services, their schemas and response support."""

    def __init__(self) -> None:
        """Start empty."""
        self.registered: dict[str, tuple] = {}

    def register(self, domain, name, handler, schema=None, supports_response=None):
        """Record one service."""
        assert domain == DOMAIN
        self.registered[name] = (handler, schema, supports_response)

    async def call(self, name: str, **data):
        """Validate the data like Home Assistant does and run the handler."""
        handler, schema, _ = self.registered[name]
        return await handler(
            SimpleNamespace(data=schema({"device_id": "device-1", **data}))
        )


@pytest.fixture
def speaker() -> RecordingSpeaker:
    """Return a recording speaker."""
    return RecordingSpeaker()


@pytest.fixture
def services(speaker) -> Services:
    """Register the services for one speaker."""
    registry = Services()
    bose_services.register_speaker_services(
        SimpleNamespace(services=registry), lambda call: speaker
    )
    return registry


@pytest.mark.parametrize(
    ("service", "data", "call"),
    [
        (
            "play_lightbar_animation",
            {"animation": "COUNTDOWN"},
            ("set_lightbar", ("COUNTDOWN", "SMOOTH", False), {}),
        ),
        (
            "play_lightbar_animation",
            {"animation": "AP_SETUP_HOLD", "transition": "IMMEDIATE", "repeat": True},
            ("set_lightbar", ("AP_SETUP_HOLD", "IMMEDIATE", True), {}),
        ),
        ("stop_lightbar_animation", {}, ("stop_lightbar", (), {})),
        ("set_tv_power", {"power": True}, ("set_peripheral_power", ("TV", "ON"), {})),
        (
            "set_tv_power",
            {"power": False, "peripheral": "SLOT_0"},
            ("set_peripheral_power", ("SLOT_0", "OFF"), {}),
        ),
        ("set_tv_input", {"input": "HDMI2"}, ("set_device_input", ("HDMI2",), {})),
        ("set_tv_channel", {"channel": "12"}, ("set_peripheral_channel", ("12",), {})),
        ("change_tv_channel", {"delta": "-1"}, ("change_peripheral_channel", (-1,), {})),
        (
            "launch_tv_app",
            {"app": "DEVICE_APP_NETFLIX"},
            ("launch_peripheral_app", ("DEVICE_APP_NETFLIX",), {}),
        ),
        ("set_favorite", {"favorite": True}, ("set_favorite", (True,), {})),
        ("set_rating", {"rating": "down"}, ("set_rating", ("DOWN",), {})),
        (
            "play_test_tones",
            {"subs": True},
            ("play_accessory_tones", (), {"rears": False, "subs": True}),
        ),
        ("adaptiq", {"action": "start"}, ("set_adaptiq", ("ACTION_ENTER",), {})),
        ("adaptiq", {}, ("get_adaptiq", (), {})),
        ("remove_connected_device", {"id": "TV"}, ("remove_device", ("TV",), {})),
        (
            "set_cable_info",
            {"cable_info": {"zipcode": "12345"}},
            ("set_device_cable_info", ({"zipcode": "12345"},), {}),
        ),
        (
            "remote_setup",
            {"action": "start", "device_type": "DEVICE_TYPE_TV"},
            (
                "set_remote_integration",
                ("ACTION_START",),
                {
                    "device_type": "DEVICE_TYPE_TV",
                    "device_brand": None,
                    "input_route": None,
                    "response": None,
                },
            ),
        ),
        ("remote_setup", {}, ("get_remote_integration", (), {})),
        (
            "list_remote_brands",
            {"device_type": "DEVICE_TYPE_TV", "filter": "Sa"},
            ("get_remote_brand_list", ("DEVICE_TYPE_TV", "Sa"), {}),
        ),
        (
            "remote_direct_entry",
            {"device_type": "DEVICE_TYPE_TV", "brand": "LG", "model": "OLED"},
            ("set_remote_direct_entry", ("DEVICE_TYPE_TV", "LG", "OLED"), {}),
        ),
    ],
)
async def test_services_call_the_speaker(
    services, speaker, service: str, data: dict, call: tuple
) -> None:
    """Each service calls its pybose function with the converted values."""
    await services.call(service, **data)

    assert speaker.calls == [call]


async def test_invalid_values_are_refused(services) -> None:
    """The schema refuses values the speaker would not understand."""
    with pytest.raises(Exception, match="value must be one of"):
        await services.call("set_tv_input", input="HDMI9")


async def test_unsupported_function_is_a_validation_error(services, speaker) -> None:
    """A function the speaker does not offer is reported, not raised as is."""
    speaker.answers["stop_lightbar"] = BoseFunctionNotSupportedException(
        "/ui/lightbar"
    )

    with pytest.raises(ServiceValidationError) as err:
        await services.call("stop_lightbar_animation")

    assert err.value.translation_key == "function_not_supported"


async def test_lightbar_animations_are_returned(services, speaker) -> None:
    """The light bar service answers with the animations the speaker lists."""
    speaker.answers["get_lightbar"] = {
        "currentValue": {"value": "COUNTDOWN"},
        "properties": {
            "supportedValues": ["COUNTDOWN", "AP_SETUP_HOLD"],
            "supportedTransitions": ["SMOOTH"],
        },
    }

    assert await services.call("get_lightbar_animations") == {
        "current": "COUNTDOWN",
        "animations": ["COUNTDOWN", "AP_SETUP_HOLD"],
        "transitions": ["SMOOTH"],
    }
    assert services.registered["get_lightbar_animations"][2] is SupportsResponse.ONLY


async def test_group_status_covers_every_active_group(services, speaker) -> None:
    """The group status lists each group with this speaker's part in it."""
    speaker.answers["get_active_groups"] = [{"activeGroupId": "group-1"}]
    speaker.answers["get_active_group_status"] = {"name": "Living room"}
    speaker.answers["get_active_group_product_status"] = {"status": "MASTER"}

    assert await services.call("get_group_status") == {
        "groups": [
            {
                "active_group_id": "group-1",
                "status": {"name": "Living room"},
                "this_speaker": {"status": "MASTER"},
            }
        ]
    }


async def test_connected_devices_skip_what_the_speaker_lacks(
    services, speaker
) -> None:
    """A speaker without assumed devices still lists the configured ones."""
    speaker.answers["get_configured_devices"] = {"configurations": []}
    speaker.answers["get_assumed_tvs"] = BoseFunctionNotSupportedException("x")
    speaker.answers["get_assumed_sources"] = {"devices": []}

    assert await services.call("get_connected_devices") == {
        "configured": {"configurations": []},
        "assumed_sources": {"devices": []},
    }


async def test_actions_without_response_return_nothing(services, speaker) -> None:
    """Services that only act do not hand the speaker's reply back."""
    speaker.answers["set_favorite"] = {"state": {}}

    assert await services.call("set_favorite", favorite=False) is None


# Entities


def _added(entity):
    """Pretend the entity is in Home Assistant, counting state writes."""
    entity.hass = FakeHass()
    entity.entity_id = "test.entity"
    entity.writes = 0

    def write():
        entity.writes += 1

    entity.async_write_ha_state = write
    return entity


async def test_update_entity_reports_an_available_update() -> None:
    """A version on offer becomes the latest version."""
    speaker = RecordingSpeaker(
        ("/system/update/status", "/system/update/start"),
        {"get_update_status": {"availableVersion": "9.0.1", "status": "UP_TO_DATE"}},
    )
    entity = BoseUpdateEntity(speaker, "9.0.0")

    await entity.async_update()

    assert entity.installed_version == "9.0.0"
    assert entity.latest_version == "9.0.1"
    assert not entity.in_progress


async def test_update_entity_follows_the_progress() -> None:
    """A running update shows its percentage until it is done."""
    speaker = RecordingSpeaker(("/system/update/status", "/system/update/start"))
    entity = _added(BoseUpdateEntity(speaker, "9.0.0"))
    await entity.async_added_to_hass()

    speaker.notify(
        "/system/update/status",
        {"availableVersion": "9.0.1", "status": "DOWNLOADING", "percent": 40},
    )
    assert entity.in_progress
    assert entity.update_percentage == 40

    speaker.notify("/system/info", {"softwareVersion": "9.0.1"})
    speaker.notify("/system/update/status", {"availableVersion": "", "status": "UP_TO_DATE"})
    assert entity.installed_version == "9.0.1"
    assert entity.latest_version == "9.0.1"
    assert not entity.in_progress


@pytest.mark.parametrize(
    "status",
    [
        "UP_TO_DATE",
        "CHECKING_FOR_CLOUD_UPDATE",
        "CHECKING_FOR_LOCAL_UPDATE",
        "INSTALLATION_PENDING",
        "CANCEL_INSTALLATION_PENDING",
        "ERROR",
    ],
)
async def test_waiting_update_is_not_in_progress(status: str) -> None:
    """An update that is not running can be installed (issue #151)."""
    speaker = RecordingSpeaker(
        ("/system/update/status", "/system/update/start"),
        {
            "get_update_status": {
                "availableVersion": "4.0.22-107+bd1201a",
                "status": status,
                "percent": 0,
            }
        },
    )
    entity = BoseUpdateEntity(speaker, "3.0.7-73+860f7e3")

    await entity.async_update()

    assert not entity.in_progress
    assert entity.update_percentage is None
    assert entity.latest_version == "4.0.22-107+bd1201a"


@pytest.mark.parametrize("status", ["DOWNLOADING", "INSTALLING"])
async def test_running_update_is_in_progress(status: str) -> None:
    """A running update is in progress even before it has a percentage."""
    speaker = RecordingSpeaker(
        answers={"get_update_status": {"availableVersion": "2", "status": status}}
    )
    entity = BoseUpdateEntity(speaker, "1")

    await entity.async_update()

    assert entity.in_progress


async def test_unknown_available_version_is_no_update() -> None:
    """The speaker's placeholder version is not offered as an update."""
    speaker = RecordingSpeaker(
        answers={
            "get_update_status": {
                "availableVersion": "0.0.0",
                "status": "CHECKING_FOR_LOCAL_UPDATE",
            }
        }
    )
    entity = BoseUpdateEntity(speaker, "9.0.0")

    await entity.async_update()

    assert entity.latest_version == "9.0.0"


async def test_failed_update_is_logged_once(caplog) -> None:
    """Polling a failed update does not repeat the warning."""
    speaker = RecordingSpeaker(
        answers={"get_update_status": {"status": "ERROR", "errorMessage": "disk full"}}
    )
    entity = BoseUpdateEntity(speaker, "1")

    await entity.async_update()
    await entity.async_update()

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "disk full" in warnings[0].getMessage()


@pytest.mark.parametrize("available", ["9.0.1", "0.0.0"])
async def test_installed_version_is_read_after_the_reboot(
    monkeypatch, available: str
) -> None:
    """A finished update is noticed without a notification (issue #151)."""
    status = {"availableVersion": "9.0.1", "status": "INSTALLING"}
    speaker = RecordingSpeaker(answers={"get_update_status": status})
    speaker.values["/system/info"] = {"softwareVersion": "9.0.0"}
    entity = BoseUpdateEntity(speaker, "9.0.0")
    entity.hass = object()
    entity.device_entry = SimpleNamespace(id="device", sw_version="9.0.0")
    updates = []
    registry = SimpleNamespace(
        async_update_device=lambda device_id, **kw: updates.append((device_id, kw))
    )
    monkeypatch.setattr("bose.update.dr.async_get", lambda hass: registry)

    await entity.async_update()
    await entity.async_update()
    assert entity.in_progress
    assert updates == []

    speaker.answers["get_update_status"] = ConnectionError()
    await entity.async_update()
    assert not entity.available

    speaker.answers["get_update_status"] = {
        "availableVersion": available,
        "status": "UP_TO_DATE",
    }
    speaker.values["/system/info"] = {"softwareVersion": "9.0.1"}
    await entity.async_update()

    assert entity.available
    assert not entity.in_progress
    assert entity.installed_version == entity.latest_version == "9.0.1"
    assert updates == [("device", {"sw_version": "9.0.1"})]


async def test_update_entity_installs() -> None:
    """Installing starts the update on the speaker."""
    speaker = RecordingSpeaker(("/system/update/status", "/system/update/start"))
    entity = _added(BoseUpdateEntity(speaker, "9.0.0"))

    await entity.async_install(None, False)

    assert speaker.calls == [("start_update", (), {})]
    assert entity.in_progress


def test_update_entity_without_start_cannot_install() -> None:
    """A speaker that cannot start an update only reports it."""
    entity = BoseUpdateEntity(RecordingSpeaker(("/system/update/status",)), "1")

    assert not entity.supported_features


@pytest.mark.parametrize(
    ("entity_class", "getter", "answer", "options", "current"),
    [
        (
            BoseMountOrientationSelect,
            "get_mount_orientation",
            {
                "orientation": "WALL",
                "properties": {"supportedOrientations": ["TABLE", "WALL"]},
            },
            ["TABLE", "WALL"],
            "WALL",
        ),
        (
            BoseUpmixerSelect,
            "get_upmixer",
            {"value": "DOLBY", "properties": {"supportedValues": ["BOSE", "DOLBY"]}},
            ["BOSE", "DOLBY"],
            "DOLBY",
        ),
    ],
)
async def test_new_selects_read_the_speaker(
    entity_class, getter, answer, options, current
) -> None:
    """The selects offer what the speaker lists and show its choice."""
    speaker = RecordingSpeaker(answers={getter: answer})
    entity = entity_class(speaker, {}, None, FakeHass())
    entity.async_write_ha_state = lambda: None

    await entity.async_update()

    assert entity.options == options
    assert entity.current_option == current


async def test_selecting_the_upmixer_sets_it() -> None:
    """Choosing an option writes it to the speaker."""
    speaker = RecordingSpeaker()
    entity = BoseUpmixerSelect(speaker, {}, None, FakeHass())

    await entity.async_select_option("DOLBY")

    assert speaker.calls == [("set_upmixer", ("DOLBY",), {})]


async def test_hpd_delay_takes_the_range_from_the_speaker() -> None:
    """The delay and its limits come from the speaker."""
    speaker = RecordingSpeaker(
        answers={
            "get_hpd_delay": {
                "delay": {"value": 300},
                "properties": {"min": 0, "max": 2000, "step": 100},
            }
        }
    )
    entity = BoseHpdDelayNumber(speaker)

    await entity.async_update()

    assert entity.native_value == 300
    assert (entity.native_min_value, entity.native_max_value) == (0, 2000)
    assert entity.native_step == 100


async def test_hpd_delay_is_written() -> None:
    """Setting the delay writes a whole number."""
    speaker = RecordingSpeaker()
    entity = _added(BoseHpdDelayNumber(speaker))

    await entity.async_set_native_value(400.0)

    assert speaker.calls == [("set_hpd_delay", (400,), {})]
    assert entity.native_value == 400


async def test_hdmi_address_switch() -> None:
    """The switch shows and sets whether the HDMI address is kept."""
    speaker = RecordingSpeaker(answers={"get_physical_address_mode": {"saveAddress": True}})
    entity = _added(BosePhysicalAddressSwitch(speaker))

    await entity.async_update()
    assert entity.is_on

    await entity.async_turn_off()
    assert speaker.calls[-1] == ("set_physical_address_mode", (False,), {})
    assert entity.is_on is False


async def test_video_format_comes_from_notifications() -> None:
    """The format is taken from the notification, never read (issue #150)."""
    speaker = RecordingSpeaker(("/video/format",))
    entity = _added(BoseVideoFormatSensor(speaker))
    entity.async_get_last_sensor_data = _no_last_data
    await entity.async_added_to_hass()

    speaker.notify("/video/format", {"format": "VF_720p"})

    assert entity.native_value == "720p"
    assert entity.available
    assert entity.writes == 1
    assert not entity.should_poll
    assert speaker.calls == []


async def test_video_format_is_restored_after_a_restart() -> None:
    """The last reported format is shown until the speaker reports a new one."""
    entity = _added(BoseVideoFormatSensor(RecordingSpeaker()))

    async def last_data():
        return SimpleNamespace(native_value="1080p")

    entity.async_get_last_sensor_data = last_data
    await entity.async_added_to_hass()

    assert entity.native_value == "1080p"


async def test_unknown_restored_video_format_is_ignored() -> None:
    """A stored value the sensor does not offer is not restored."""
    entity = _added(BoseVideoFormatSensor(RecordingSpeaker()))

    async def last_data():
        return SimpleNamespace(native_value="2160p")

    entity.async_get_last_sensor_data = last_data
    await entity.async_added_to_hass()

    assert entity.native_value is None


async def _no_last_data():
    return None


async def test_failed_reads_make_the_new_entities_unavailable() -> None:
    """A speaker that does not answer leaves the entity unavailable."""
    error = TimeoutError("no answer")
    speaker = RecordingSpeaker(
        answers={
            "get_hpd_delay": error,
            "get_physical_address_mode": error,
            "get_update_status": error,
        }
    )
    entities = [
        BoseHpdDelayNumber(speaker),
        BosePhysicalAddressSwitch(speaker),
        BoseUpdateEntity(speaker, "1"),
    ]

    for entity in entities:
        await entity.async_update()

    assert [entity.available for entity in entities] == [False] * 3


ALL_ACTIONS = (
    "/content/selectLastSource",
    "/content/selectLastStreamingSource",
    "/device/configuredDevices",
    "/device/peripheral/power",
    "/device/peripheral/channel/delta",
    "/accessories/playTones",
)


def _keys(buttons) -> list[str]:
    return [button.translation_key for button in buttons]


async def test_tv_buttons_need_a_configured_tv() -> None:
    """TV buttons appear only when the soundbar has a TV set up."""
    no_tv = RecordingSpeaker(ALL_ACTIONS, {"get_configured_devices": {"configurations": []}})
    with_tv = RecordingSpeaker(
        ALL_ACTIONS, {"get_configured_devices": {"configurations": [{"id": "TV"}]}}
    )

    without = _keys(await _action_buttons(no_tv, None))
    with_ = _keys(await _action_buttons(with_tv, None))

    assert without == ["last_source", "last_streaming_source"]
    assert with_ == without + [description.key for description in TV_BUTTONS]


async def test_test_tone_buttons_follow_the_accessories() -> None:
    """Only connected accessories get a test tone button."""
    speaker = RecordingSpeaker(ALL_ACTIONS, {"get_configured_devices": {}})

    buttons = await _action_buttons(speaker, {"subs": [{"type": "BASS"}], "rears": []})

    assert "test_tone_subs" in _keys(buttons)
    assert "test_tone_rears" not in _keys(buttons)


async def test_buttons_need_the_capability() -> None:
    """A speaker without these endpoints gets none of the buttons."""
    speaker = RecordingSpeaker((), {"get_configured_devices": {"configurations": [{"id": "TV"}]}})

    assert await _action_buttons(speaker, {"subs": [{}], "rears": [{}]}) == []


async def test_tv_power_button_switches_the_tv() -> None:
    """Pressing a button runs its pybose function."""
    speaker = RecordingSpeaker(
        ALL_ACTIONS, {"get_configured_devices": {"configurations": [{"id": "TV"}]}}
    )
    buttons = {
        button.translation_key: button
        for button in await _action_buttons(speaker, None)
    }

    await buttons["tv_power_off"].async_press()
    await buttons["tv_channel_down"].async_press()

    assert speaker.calls[-2:] == [
        ("set_peripheral_power", ("TV", "OFF"), {}),
        ("change_peripheral_channel", (-1,), {}),
    ]


# Media player


def _player(speaker) -> BoseMediaPlayer:
    player = object.__new__(BoseMediaPlayer)
    player.speaker = speaker
    player.entity_id = "media_player.test"
    player.async_write_ha_state = lambda: None
    return player


async def test_volume_steps_use_the_speaker_step() -> None:
    """Volume up and down use the speaker's own step and show the result."""
    speaker = RecordingSpeaker(
        ("/audio/volume/increment", "/audio/volume/decrement"),
        {"volume_up": {"value": 31, "muted": False}, "volume_down": {}},
    )
    player = _player(speaker)
    player._attr_volume_level = 0.3  # noqa: SLF001

    await player.async_volume_up()
    assert player.volume_level == 0.31

    # A reply without a volume must not reset it to zero.
    await player.async_volume_down()
    assert player.volume_level == 0.31
    assert [call[0] for call in speaker.calls] == ["volume_up", "volume_down"]


async def test_unjoin_leaves_the_group_without_the_master() -> None:
    """A group member leaves on its own, the master is not needed."""
    speaker = RecordingSpeaker(("/grouping/activeGroups/leave",))
    player = _player(speaker)
    player._attr_group_members = ["media_player.master", "media_player.test"]  # noqa: SLF001
    player._active_group_id = "group-1"  # noqa: SLF001

    await player.async_unjoin_player()

    assert speaker.calls == [("leave_active_group", ("group-1",), {})]

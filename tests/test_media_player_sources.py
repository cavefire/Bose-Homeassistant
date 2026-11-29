"""Tests for source tracking on the Bose media player."""

from bose.media_player import BoseMediaPlayer
from pybose.BoseResponse import ContentNowPlaying
from pybose.BoseSpeaker import BoseFunctionNotSupportedException
import pytest

from .conftest import FakeSpeaker

PHONE = {"mac": "AA:BB", "name": "Phone", "deviceClass": "phone"}
SINK_STATUS_WITH_PHONE = {"activeDevice": "AA:BB", "devices": [PHONE]}


def _player(source: str, now_playing: dict) -> BoseMediaPlayer:
    """Build a media player mid-flight, without its full setup."""
    player = object.__new__(BoseMediaPlayer)
    player._attr_source = source  # noqa: SLF001
    player._attr_source_list = ["TV", "Optical"]  # noqa: SLF001
    player._bluetooth_devices = {}  # noqa: SLF001
    player._source_renames = {}  # noqa: SLF001
    player._now_playing_result = ContentNowPlaying(now_playing)  # noqa: SLF001
    return player


def test_connected_phone_does_not_override_tv(tv_now_playing):
    """A phone that stays connected must not snap the source back (issue #93)."""
    player = _player("TV", tv_now_playing)

    player._parse_bluetooth_sink_status(SINK_STATUS_WITH_PHONE)  # noqa: SLF001

    assert player.source == "TV"
    # The phone is still offered as a source to switch back to.
    assert "Bluetooth: Phone" in player.source_list


def test_playing_phone_becomes_the_source(bluetooth_now_playing):
    """When Bluetooth is what plays, the connected device is the source."""
    player = _player("TV", bluetooth_now_playing)

    player._parse_bluetooth_sink_status(SINK_STATUS_WITH_PHONE)  # noqa: SLF001

    assert player.source == "Bluetooth: Phone"


def test_source_list_keeps_product_inputs_when_phone_connects(tv_now_playing):
    """Connecting a phone adds it to the list without dropping TV."""
    player = _player("TV", tv_now_playing)

    player._parse_bluetooth_sink_status(SINK_STATUS_WITH_PHONE)  # noqa: SLF001

    assert player.source_list == ["TV", "Optical", "Bluetooth: Phone"]


class ReachedSources(Exception):
    """Raised once the update got past the Bluetooth reads."""


class BluetoothCoordinator:
    """A coordinator whose Bluetooth reads raise or answer as configured."""

    def __init__(self, sink_status) -> None:
        """Use the given sink status answer or exception."""
        self.sink_status = sink_status
        self.reads: list[str] = []

    async def get_now_playing(self):
        return {}

    async def get_audio_volume(self):
        return {}

    async def get_bluetooth_sink_status(self):
        self.reads.append("/bluetooth/sink/status")
        if isinstance(self.sink_status, Exception):
            raise self.sink_status
        return self.sink_status

    async def get_bluetooth_sink_list(self):
        self.reads.append("/bluetooth/sink/list")
        return {"devices": [PHONE]}

    async def get_bluetooth_source_status(self):
        self.reads.append("/bluetooth/source/status")
        return {}

    async def get_sources(self):
        raise ReachedSources


BLUETOOTH = (
    "/bluetooth/sink/status",
    "/bluetooth/sink/list",
    "/bluetooth/source/status",
)


@pytest.mark.parametrize(
    ("capabilities", "sink_status", "reads"),
    [
        pytest.param(
            BLUETOOTH,
            BoseFunctionNotSupportedException(
                "Resource /bluetooth/sink/status is not supported by the device."
            ),
            list(BLUETOOTH),
            id="unsupported_sink_status",
        ),
        pytest.param(
            BLUETOOTH[1:],
            SINK_STATUS_WITH_PHONE,
            list(BLUETOOTH[1:]),
            id="sink_status_not_advertised",
        ),
        pytest.param((), SINK_STATUS_WITH_PHONE, [], id="no_bluetooth"),
    ],
)
async def test_missing_bluetooth_does_not_abort_the_update(
    tv_now_playing, capabilities, sink_status, reads
):
    """An unsupported Bluetooth resource skips only itself (issue #129)."""
    player = _player("TV", tv_now_playing)
    player.speaker = FakeSpeaker(capabilities=capabilities)
    player.coordinator = BluetoothCoordinator(sink_status)
    player._parse_now_playing = lambda data: None  # noqa: SLF001
    player._parse_audio_volume = lambda data: None  # noqa: SLF001

    async def no_audio_format():
        return None

    player._refresh_audio_format = no_audio_format  # noqa: SLF001

    with pytest.raises(ReachedSources):
        await player.async_update()

    assert player.coordinator.reads == reads

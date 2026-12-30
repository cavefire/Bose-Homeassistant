"""Tests for the Bose media player entity."""

import asyncio
import threading
from types import SimpleNamespace

from bose import media_player
from bose.const import SIGNAL_OPTIONS_UPDATED
from bose.media_player import BoseMediaPlayer
from pychromecast.error import RequestTimeout
import pytest

from .conftest import FakeSpeaker


class FakeEntry:
    """Config entry that runs its background tasks."""

    entry_id = "entry-1"

    def __init__(self, **options):
        """Store the options."""
        self.options = options
        self.tasks = []

    def async_create_background_task(self, hass, target, name):
        """Run the task."""
        self.tasks.append(asyncio.create_task(target, name=name))
        return self.tasks[-1]


async def test_options_update_survives_a_failing_refresh():
    """A failed refresh must not become an unretrieved task exception.

    The speaker may reject a fresh token until its clock catches up (issue #78).
    """
    player = object.__new__(BoseMediaPlayer)
    player.entity_id = "media_player.test"
    player._load_linked_media_players = lambda: None  # noqa: SLF001
    player._setup_linked_player_listeners = lambda: None  # noqa: SLF001
    written = []
    player.async_write_ha_state = lambda: written.append(True)

    async def failing_update():
        raise ValueError(
            "'GET /content/nowPlaying' returned 401: JWT not before check failed"
        )

    player.async_update = failing_update

    # Must not raise, and the state write still happens.
    await player._async_options_updated()  # noqa: SLF001
    assert written


async def test_options_signal_refreshes_the_player(monkeypatch):
    """Option changes arrive as a signal, not through an update listener (issue #127).

    Home Assistant 2026.12 only allows update listeners that schedule a reload,
    and 2026.11 already refuses to reauthenticate an entry that has one.
    """
    connected = {}

    def fake_connect(hass, signal, target):
        connected[signal] = target
        return lambda: connected.pop(signal)

    monkeypatch.setattr(media_player, "async_dispatcher_connect", fake_connect)
    player = object.__new__(BoseMediaPlayer)
    player.hass = object()
    player.speaker = FakeSpeaker()
    player._config_entry = FakeEntry()  # noqa: SLF001
    player._speaker_ip = None  # noqa: SLF001
    refreshed = []

    async def options_updated():
        refreshed.append(True)

    player._async_options_updated = options_updated  # noqa: SLF001

    await player.async_added_to_hass()

    signal = SIGNAL_OPTIONS_UPDATED.format("entry-1")
    await connected[signal]()
    assert refreshed

    # Removing the entity stops listening.
    for remove in player._on_remove:  # noqa: SLF001
        remove()
    assert signal not in connected


async def test_removal_closes_the_chromecast_connection():
    """Removing the entity disconnects Chromecast, which nothing else does (#125)."""
    calls = []

    class Hass:
        async def async_add_executor_job(self, func, *args):
            return func(*args)

    class Cast:
        def disconnect(self, timeout):
            calls.append(timeout)

    player = object.__new__(BoseMediaPlayer)
    player.hass = Hass()
    player._chromecast_device = Cast()  # noqa: SLF001
    player._media_controller = object()  # noqa: SLF001

    await player.async_will_remove_from_hass()

    assert calls == [5]
    assert player._chromecast_device is None  # noqa: SLF001


class FakeCast:
    """Chromecast whose connection can fail or hang."""

    def __init__(self, error=None, hangs=False):
        """Set how connecting ends."""
        self.error = error
        self.hangs = hangs
        self.waiting = threading.Event()
        self.stopped = threading.Event()
        self.timeouts = []
        self.media_controller = object()
        self.socket_client = SimpleNamespace(disconnect=self.stopped.set)

    def wait(self, timeout=None):
        """Connect."""
        self.timeouts.append(timeout)
        self.waiting.set()
        if self.hangs:
            self.stopped.wait(5)
        if self.error is not None:
            raise self.error


@pytest.fixture
def cast_player(monkeypatch):
    """Return a function that creates a player and the log of what it did."""

    def create(cast, found=(True,), **options):
        log = SimpleNamespace(browsers=[], stopped=[], enabled=[], states=0)
        found = iter(found)

        class Browser:
            def __init__(self, listener, zc):
                info = SimpleNamespace(host="1.2.3.4", friendly_name="Kitchen")
                self.devices = {"uuid": info} if next(found) else {}
                log.browsers.append(self)

            def start_discovery(self):
                pass

        async def instance(hass):
            return object()

        class Hass:
            async def async_add_executor_job(self, func, *args):
                return await asyncio.to_thread(func, *args)

        monkeypatch.setattr(media_player, "CHROMECAST_DISCOVERY_TIME", 0)
        monkeypatch.setattr(media_player, "CastBrowser", Browser)
        monkeypatch.setattr(media_player.zeroconf, "async_get_instance", instance)
        monkeypatch.setattr(
            media_player.discovery, "stop_discovery", log.stopped.append
        )
        monkeypatch.setattr(
            media_player.pychromecast,
            "get_chromecast_from_cast_info",
            lambda info, zc: cast,
        )
        monkeypatch.setattr(
            media_player, "async_dispatcher_connect", lambda *args: lambda: None
        )

        async def set_chromecast(enable):
            log.enabled.append(enable)

        def write_state():
            log.states += 1

        player = object.__new__(BoseMediaPlayer)
        player.hass = Hass()
        player.speaker = FakeSpeaker()
        player.speaker.set_chromecast = set_chromecast
        player.async_write_ha_state = write_state
        player._speaker_ip = "1.2.3.4"  # noqa: SLF001
        player._chromecast_device = None  # noqa: SLF001
        player._media_controller = None  # noqa: SLF001
        player._config_entry = FakeEntry(**options)  # noqa: SLF001
        return player, log

    return create


async def test_chromecast_is_connected(cast_player):
    """The wait is limited and the player offers media playback afterwards."""
    cast = FakeCast()
    player, log = cast_player(cast)

    await player._async_setup_chromecast()  # noqa: SLF001

    assert player._chromecast_device is cast  # noqa: SLF001
    assert player._media_controller is cast.media_controller  # noqa: SLF001
    assert cast.timeouts == [media_player.CHROMECAST_CONNECT_TIMEOUT]
    assert log.states == 1
    assert log.stopped == log.browsers
    assert not cast.stopped.is_set()


async def test_unreachable_chromecast_is_given_up(cast_player, caplog):
    """Cast is optional, a failure leaves nothing running (issue #156)."""
    cast = FakeCast(error=RequestTimeout("wait", 30))
    player, log = cast_player(cast)

    await player._async_setup_chromecast()  # noqa: SLF001

    assert player._chromecast_device is None  # noqa: SLF001
    assert player._media_controller is None  # noqa: SLF001
    assert cast.stopped.is_set()
    assert log.stopped == log.browsers
    assert not log.enabled
    assert "Could not connect to the Chromecast" in caplog.text


async def test_chromecast_does_not_block_startup(cast_player):
    """Adding the entity does not wait, and removing it stops the attempt (#156)."""
    cast = FakeCast(hangs=True)
    player, log = cast_player(cast)

    await asyncio.wait_for(player.async_added_to_hass(), 1)
    assert await asyncio.to_thread(cast.waiting.wait, 5)

    for remove in player._on_remove:  # noqa: SLF001
        remove()
    (task,) = player._config_entry.tasks  # noqa: SLF001
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cast.stopped.is_set()
    assert log.stopped == log.browsers
    assert player._chromecast_device is None  # noqa: SLF001


@pytest.mark.parametrize(
    ("auto_enable", "found", "enabled", "connected"),
    [
        (True, (False, True), [True], True),
        (True, (False, False), [True], False),
        (False, (False,), [], False),
    ],
)
async def test_chromecast_is_enabled_if_it_is_missing(
    cast_player, auto_enable, found, enabled, connected
):
    """Chromecast is enabled once, unless the option is off."""
    player, log = cast_player(FakeCast(), found, chromecast_auto_enable=auto_enable)

    await player._async_setup_chromecast()  # noqa: SLF001

    assert log.enabled == enabled
    assert (player._chromecast_device is not None) == connected  # noqa: SLF001
    assert len(log.browsers) == len(found)
    assert log.stopped == log.browsers

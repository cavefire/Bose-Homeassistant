"""Tests for the Bose media player entity."""

from types import SimpleNamespace

from bose import media_player
from bose.const import SIGNAL_OPTIONS_UPDATED
from bose.media_player import BoseMediaPlayer

from .conftest import FakeSpeaker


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
    player._config_entry = SimpleNamespace(entry_id="entry-1")  # noqa: SLF001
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

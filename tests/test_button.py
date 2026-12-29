"""Tests for setting up the buttons."""

from types import SimpleNamespace

from bose.button import BoseBluetoothPairButton, async_setup_entry
from bose.const import DOMAIN
import pytest


@pytest.mark.parametrize("settings", [TimeoutError("no response"), {}])
async def test_buttons_without_presets(hass, speaker, settings) -> None:
    """A speaker that does not return its presets keeps its other buttons."""

    async def get_product_settings():
        if isinstance(settings, Exception):
            raise settings
        return settings

    speaker.get_product_settings = get_product_settings
    speaker.capabilities = ("/bluetooth/sink/pairable",)
    hass.data = {DOMAIN: {"entry-1": {"speaker": speaker}}}
    entry = SimpleNamespace(entry_id="entry-1", async_on_unload=lambda unload: None)
    added = []

    await async_setup_entry(hass, entry, lambda entities, **_: added.extend(entities))

    assert [type(entity) for entity in added] == [BoseBluetoothPairButton]

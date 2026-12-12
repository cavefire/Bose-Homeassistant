"""One-time notice asking the community for help with cloud-free control."""

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN

NOTICE_ID = f"{DOMAIN}_cloud_help_wanted"
NOTICE_URL = "https://github.com/cavefire/pybose/issues/21"
NOTICE_TITLE = "Bose: help keep your speakers working without the cloud"
NOTICE_MESSAGE = (
    "Your Bose speakers need the Bose cloud to be controlled, even on your "
    "local network. Bose already shut down the cloud for older SoundTouch "
    "devices, and the current devices may share that fate one day.\n\n"
    "I found a way to control the Bose Music Amplifier without the cloud and "
    "I am working on the other devices. Please read the issue: it explains "
    "why you should **prevent firmware updates for now** and how you can "
    "help.\n\n"
    f"### [👉 Click here to read the issue and help]({NOTICE_URL})\n\n"
    "Dismiss this notification and it will not be shown again."
)

STORAGE_KEY = f"{DOMAIN}.notices"
STORAGE_VERSION = 1
DATA_NOTICE_STARTED = f"{DOMAIN}_notice_started"


async def async_show_notice(hass: HomeAssistant) -> None:
    """Show the notice once per Home Assistant run until the user dismisses it."""
    if hass.data.get(DATA_NOTICE_STARTED):
        return
    hass.data[DATA_NOTICE_STARTED] = True

    store: Store[dict[str, bool]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
    data = await store.async_load() or {}
    if data.get(NOTICE_ID):
        return

    @callback
    def _notifications_updated(
        update_type: persistent_notification.UpdateType,
        notifications: dict[str, persistent_notification.Notification],
    ) -> None:
        if (
            update_type is not persistent_notification.UpdateType.REMOVED
            or NOTICE_ID not in notifications
        ):
            return
        unsubscribe()
        data[NOTICE_ID] = True
        store.async_delay_save(lambda: data, 0)

    unsubscribe = persistent_notification.async_register_callback(
        hass, _notifications_updated
    )
    persistent_notification.async_create(
        hass, NOTICE_MESSAGE, title=NOTICE_TITLE, notification_id=NOTICE_ID
    )

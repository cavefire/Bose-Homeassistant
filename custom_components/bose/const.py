"""Constants for the Bose integration."""

import logging

DOMAIN = "bose"

# Token Refresh Delay is how long between each check if the token is valid
# Token Retry Delay is how long before each retry if refresh fails
TOKEN_REFRESH_DELAY = 3600  # seconds
# How long pybose waits for a speaker to answer a request. A speaker that is offline or in standby simply stays quiet.
REQUEST_TIMEOUT = 10  # seconds
TOKEN_RETRY_DELAY = 120  # seconds

CONF_LOCAL_CONTROL = "local_control"
CONF_STATIC_TOKEN = "static_token"
ACCOUNT_REQUIRED_STATUSES = (401, 403)

# Options key for Chromecast auto-enable setting
CONF_CHROMECAST_AUTO_ENABLE = "chromecast_auto_enable"

# Sent with the config entry id when the options flow saved new options.
SIGNAL_OPTIONS_UPDATED = f"{DOMAIN}_options_updated_{{}}"


_LOGGER = logging.getLogger("bose")

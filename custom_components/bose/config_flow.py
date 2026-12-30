"""Config flow for Bose integration."""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
import json
import time
from typing import TYPE_CHECKING, Any

import jwt
from pybose.BoseAuth import BoseAuth
from pybose.BoseDiscovery import BoseDiscovery
from pybose.BoseSpeaker import BoseRequestException, BoseSpeaker
import voluptuous as vol
from zeroconf import ServiceBrowser

from homeassistant import config_entries
import homeassistant.components.zeroconf
from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import selector, translation as translation_helper
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.util import dt as dt_util

from .const import (
    _LOGGER,
    ACCOUNT_REQUIRED_STATUSES,
    CONF_ANALYTICS,
    CONF_CHROMECAST_AUTO_ENABLE,
    DEFAULT_ANALYTICS,
    CONF_LOCAL_CONTROL,
    CONF_STATIC_TOKEN,
    DOMAIN,
    REQUEST_TIMEOUT,
    SIGNAL_OPTIONS_UPDATED,
)

# pybose waits for the speaker forever. Without a limit a speaker that never answers keeps the flow hanging, which the frontend reports as "Unknown error occurred" without a single line in the log.
CONNECT_TIMEOUT = 15

BOSE_SERVICE_TYPE = "_bose-passport._tcp.local."
SPEAKER_PORT = 8082


async def async_fetch_speaker_info(auth: BoseAuth, ip: str) -> tuple[str, dict]:
    """Connect to a speaker just long enough to read its identity."""
    speaker = BoseSpeaker(bose_auth=auth, host=ip, request_timeout=REQUEST_TIMEOUT)
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            await speaker.connect()
            system_info = await speaker.get_system_info()
            return speaker.get_device_id(), system_info
    finally:
        try:
            async with asyncio.timeout(5):
                await speaker.disconnect()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not close the connection to %s cleanly", ip)


async def async_is_reachable(ip: str) -> bool:
    """Return whether the speaker accepts connections from here at all.

    Its firewall silently drops connections from outside its own subnet, while
    discovery may still work across networks (issue #152).
    """
    try:
        async with asyncio.timeout(5):
            _, writer = await asyncio.open_connection(ip, SPEAKER_PORT)
    except OSError:  # includes TimeoutError
        return False
    writer.close()
    return True


async def async_probe_local_control(ip: str) -> tuple[str, dict] | None:
    """Return the identity of a speaker that accepts an empty token.

    Return None if the speaker needs a token from the Bose cloud.
    """
    try:
        return await async_fetch_speaker_info(BoseAuth(use_empty_token=True), ip)
    except BoseRequestException as err:
        if err.http_status not in ACCOUNT_REQUIRED_STATUSES:
            raise
        _LOGGER.debug("The speaker at %s needs a Bose account: %s", ip, err)
        return None


async def Discover_Bose_Devices(hass: HomeAssistant):
    """Discover devices using BoseDiscovery in an executor."""
    zeroconf = await homeassistant.components.zeroconf.async_get_instance(hass)

    def _run_discovery():
        """Browse for one second, then stop the browser again."""
        discovery = BoseDiscovery(zeroconf=zeroconf)
        # pybose's discover_devices() never cancels its ServiceBrowser and closes
        # the Zeroconf instead, which Home Assistant's shared instance ignores, so
        # every call leaked a browser thread (issue #123).
        browser = ServiceBrowser(
            zeroconf,
            BOSE_SERVICE_TYPE,
            handlers=[discovery._on_service_state_change],  # noqa: SLF001
        )
        try:
            time.sleep(1)
        finally:
            browser.cancel()
        return [
            {
                "ip": device["IP"],
                "guid": device["GUID"],
            }
            for device in discovery.devices
        ]

    return await hass.async_add_executor_job(_run_discovery)


class InvalidStaticTokenError(Exception):
    """The text is not token JSON with a usable access token."""


TROUBLESHOOTING_URL = (
    "https://github.com/cavefire/Bose-Homeassistant#troubleshooting"
)
STATIC_TOKEN_HELP_URL = "https://github.com/cavefire/pybose/wiki/Using-a-static-token-to-stop-the-cloud-need"
# Links in the analytics consent text. Hassfest refuses URLs inside strings.
ANALYTICS_PLACEHOLDERS = {
    "privacy_url": "https://github.com/cavefire/Bose-Homeassistant/blob/main/PRIVACY.md",
    "imprint_url": "https://cavefire.net/imprint",
}


@dataclass(frozen=True)
class StaticToken:
    """An access token that is used as it is, without ever refreshing it."""

    access_token: str
    bose_person_id: str
    valid_from: datetime | None
    valid_until: datetime


def parse_static_token(text: str) -> StaticToken:
    """Parse the token JSON that pybose's examples/auth.py prints.

    Raise InvalidStaticTokenError if it is not such JSON or its access token is no
    JWT with an expiry.
    """
    try:
        data = json.loads(text)
    except ValueError as err:
        raise InvalidStaticTokenError("The token is no JSON") from err
    if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
        raise InvalidStaticTokenError("No access_token in the token JSON")
    return static_token_from_jwt(
        data["access_token"],
        data.get("bose_person_id") or data.get("bosePersonID") or "",
    )


def static_token_from_jwt(access_token: str, bose_person_id: str) -> StaticToken:
    """Read the validity of an access token.

    Raise InvalidStaticTokenError if it is no JWT with an expiry.
    """
    try:
        claims = jwt.decode(access_token, options={"verify_signature": False})
    except jwt.PyJWTError as err:
        raise InvalidStaticTokenError("The access token is no JWT") from err
    if not isinstance(claims.get("exp"), int | float):
        raise InvalidStaticTokenError("The access token has no expiry")
    start = claims.get("nbf", claims.get("iat"))
    return StaticToken(
        access_token=access_token,
        bose_person_id=bose_person_id,
        valid_from=dt_util.utc_from_timestamp(start)
        if isinstance(start, int | float)
        else None,
        valid_until=dt_util.utc_from_timestamp(claims["exp"]),
    )


def _format_time(value: datetime | None) -> str:
    """Return the time in Home Assistant's time zone, or "-" if unknown."""
    if value is None:
        return "-"
    return dt_util.as_local(value).strftime("%Y-%m-%d %H:%M:%S %Z")


def _markdown_list(items: Iterable[str], empty: str) -> str:
    """Return the items as a Markdown list, or the empty text without items."""
    return "\n".join(f"- {item}" for item in items) or empty


class BoseConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Bose integration."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the Bose config flow."""
        # Discovered speakers not set up yet, see _async_probe_discovered.
        self._probed: dict[str, tuple[str, dict] | None] | None = None
        self.mail = None
        self.password = None
        self._auth = None
        self._discovered_device = None
        self._local_identity: tuple[str, dict] | None = None
        self._account_ip: str | None = None
        self._obtained_token: tuple[StaticToken, str, dict] | None = None
        self._reauth_entry = None
        # Why the last login failed, shown in the form (issues #126, #131).
        self._login_failure_reason: str | None = None
        self._pending_entry: dict[str, Any] | None = None

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> OptionsFlow:
        """Get the options flow for this handler."""
        return BoseOptionsFlowHandler(config_entry)

    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        """Let the user pick a discovered speaker or enter its address."""
        if self._probed is None:
            self._probed = await self._async_probe_discovered()

        if user_input is not None:
            ip = user_input["device"]
            if ip == "manual" or ip not in self._probed:
                return await self.async_step_manual_ip()
            identity = self._probed[ip]
            if identity is None:
                self._account_ip = ip
                return await self.async_step_auth_method()
            return await self._async_create_local_entry(ip, *identity)

        texts = await self._async_selector_texts()
        local = {
            ip: f"{identity[1]['name']} ({ip})"
            for ip, identity in self._probed.items()
            if identity is not None
        }
        cloud = {ip: ip for ip, identity in self._probed.items() if identity is None}
        options = [
            *(
                selector.SelectOptionDict(value=ip, label=f"{label} · {texts['local']}")
                for ip, label in local.items()
            ),
            *(
                selector.SelectOptionDict(value=ip, label=f"{label} · {texts['cloud']}")
                for ip, label in cloud.items()
            ),
            selector.SelectOptionDict(value="manual", label=texts["manual"]),
        ]

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "device", default=options[0]["value"]
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=options, mode=selector.SelectSelectorMode.LIST
                        )
                    ),
                }
            ),
            description_placeholders={
                "local_speakers": _markdown_list(local.values(), texts["none"]),
                "cloud_speakers": _markdown_list(cloud.values(), texts["none"]),
            },
        )

    async def _async_probe_discovered(self) -> dict[str, tuple[str, dict] | None]:
        """Probe every discovered speaker that is not set up yet with an empty token.

        Map each address to the speaker's identity, or to None if it needs a
        Bose account. Speakers that do not answer are left out.
        """
        try:
            devices = await Discover_Bose_Devices(self.hass)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Discovery failed")
            return {}

        configured = {
            entry.data.get("guid")
            for entry in self._async_current_entries(include_ignore=False)
        }
        devices = [device for device in devices if device["guid"] not in configured]
        results = await asyncio.gather(
            *(async_probe_local_control(device["ip"]) for device in devices),
            return_exceptions=True,
        )

        probed: dict[str, tuple[str, dict] | None] = {}
        for device, result in zip(devices, results, strict=True):
            if isinstance(result, BaseException):
                _LOGGER.debug(
                    "Leaving out the speaker at %s, it did not answer: %s",
                    device["ip"],
                    result,
                )
                continue
            probed[device["ip"]] = result
        return probed

    async def _async_selector_texts(self) -> dict[str, str]:
        """Return the texts of the speaker list in the user's language."""
        texts = {
            "local": "no account needed",
            "cloud": "Bose account required",
            "manual": "Enter IP address manually",
            "none": "None found",
        }
        try:
            translations = await translation_helper.async_get_translations(
                self.hass, self.hass.config.language, "selector", integrations=[DOMAIN]
            )
        except ValueError, RuntimeError:
            return texts
        return {
            key: translations.get(
                f"component.{DOMAIN}.selector.speaker.options.{key}", default
            )
            for key, default in texts.items()
        }

    async def async_step_manual_ip(self, user_input=None) -> ConfigFlowResult:
        """Handle manual IP entry."""
        if user_input is not None:
            return await self._async_setup_without_account(user_input["manual_ip"])

        # Show the form for manual IP input
        data_schema = vol.Schema(
            {
                vol.Required("manual_ip"): str,
            }
        )

        try:
            translations = await translation_helper.async_get_translations(
                self.hass, self.hass.config.language, "config", integrations=[DOMAIN]
            )
            manual_note = translations.get(
                f"component.{DOMAIN}.config.step.user.data.manual_ip",
                "Enter the IP address of your Bose device manually if it wasn't discovered.",
            )
        except ValueError, RuntimeError:
            manual_note = "Enter the IP address of your Bose device manually if it wasn't discovered."

        return self.async_show_form(
            step_id="manual_ip",
            data_schema=data_schema,
            description_placeholders={"note": manual_note},
        )

    async def _async_setup_without_account(self, ip: str) -> ConfigFlowResult:
        """Set up a speaker that accepts an empty token, or ask for the account."""
        try:
            identity = await async_probe_local_control(ip)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Failed to connect to the speaker at %s", ip)
            return self.async_abort(reason="connect_failed")

        if identity is None:
            self._account_ip = ip
            return await self.async_step_auth_method()
        return await self._async_create_local_entry(ip, *identity)

    async def async_step_auth_method(self, user_input=None) -> ConfigFlowResult:
        """Let the user choose between the Bose account and a static token."""
        account_step = "zeroconf_confirm" if self._discovered_device else "account"
        return self.async_show_menu(
            step_id="auth_method",
            menu_options=[account_step, "static_token_method"],
            description_placeholders={"ip": self._account_ip or ""},
        )

    async def async_step_static_token_method(self, user_input=None) -> ConfigFlowResult:
        """Let the user paste a token or sign in once to obtain one."""
        return self.async_show_menu(
            step_id="static_token_method",
            menu_options=["static_token", "static_token_login"],
            description_placeholders={"help_url": STATIC_TOKEN_HELP_URL},
        )

    async def async_step_static_token(self, user_input=None) -> ConfigFlowResult:
        """Set up a speaker with a pasted token that is never refreshed."""
        if TYPE_CHECKING:
            assert self._account_ip is not None

        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                token = parse_static_token(user_input[CONF_STATIC_TOKEN])
            except InvalidStaticTokenError as err:
                _LOGGER.debug("Invalid static token: %s", err)
                errors["base"] = "invalid_token"
            else:
                if identity := await self._async_check_static_token(token, errors):
                    return await self._async_create_static_token_entry(token, *identity)

        return self.async_show_form(
            step_id="static_token",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_STATIC_TOKEN): selector.TextSelector(
                        selector.TextSelectorConfig(multiline=True)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={"ip": self._account_ip},
        )

    async def async_step_static_token_login(self, user_input=None) -> ConfigFlowResult:
        """Sign in once and keep only the access token, which is never refreshed."""
        if TYPE_CHECKING:
            assert self._account_ip is not None

        errors: dict[str, str] = {}
        if user_input is not None:
            tokens = await self.hass.async_add_executor_job(
                self._login, user_input["mail"], user_input["password"]
            )
            if not tokens:
                errors["base"] = self._login_error()
            else:
                try:
                    token = static_token_from_jwt(
                        tokens["access_token"], tokens["bose_person_id"]
                    )
                except InvalidStaticTokenError:
                    _LOGGER.exception("The Bose cloud returned an unusable token")
                    errors["base"] = "auth_failed"
                else:
                    if identity := await self._async_check_static_token(token, errors):
                        self._obtained_token = (token, *identity)
                        return await self.async_step_static_token_obtained()

        return self.async_show_form(
            step_id="static_token_login",
            data_schema=vol.Schema(
                {
                    vol.Required("mail"): str,
                    vol.Required("password"): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "ip": self._account_ip,
                "reason": self._login_failure_reason or "",
            },
        )

    async def async_step_static_token_obtained(
        self, user_input=None
    ) -> ConfigFlowResult:
        """Show the obtained token so it can be kept, before setting up the speaker."""
        if TYPE_CHECKING:
            assert self._obtained_token is not None

        token, guid, system_info = self._obtained_token
        if user_input is not None:
            return await self._async_create_static_token_entry(token, guid, system_info)

        return self.async_show_form(
            step_id="static_token_obtained",
            description_placeholders={
                # The JSON the static token step accepts.
                "token_json": json.dumps(
                    {
                        "access_token": token.access_token,
                        "bose_person_id": token.bose_person_id,
                    }
                ),
                "valid_from": _format_time(token.valid_from),
                "valid_until": _format_time(token.valid_until),
            },
        )

    async def _async_check_static_token(
        self, token: StaticToken, errors: dict[str, str]
    ) -> tuple[str, dict] | None:
        """Return the identity of the speaker if it accepts the token, else fill in errors."""
        if TYPE_CHECKING:
            assert self._account_ip is not None

        auth = BoseAuth()
        auth.set_access_token(token.access_token, "", token.bose_person_id)
        try:
            return await async_fetch_speaker_info(auth, self._account_ip)
        except Exception as err:  # noqa: BLE001
            if (
                isinstance(err, BoseRequestException)
                and err.http_status in ACCOUNT_REQUIRED_STATUSES
            ):
                _LOGGER.debug("The speaker rejected the static token: %s", err)
                errors["base"] = "token_rejected"
            else:
                _LOGGER.exception(
                    "Failed to connect to the speaker at %s", self._account_ip
                )
                errors["base"] = "cannot_connect"
            return None

    async def _async_create_static_token_entry(
        self, token: StaticToken, guid: str, system_info: dict
    ) -> ConfigFlowResult:
        """Create the entry of a speaker that is controlled with a static token."""
        if TYPE_CHECKING:
            assert self._account_ip is not None

        if not system_info:
            return self.async_abort(reason="info_failed")

        await self.async_set_unique_id(guid)
        self._abort_if_unique_id_configured()
        if self._entry_for_guid(guid) is not None:
            return self.async_abort(reason="already_configured")

        return await self._async_ask_analytics(
            title=f"{system_info['name']}",
            data={
                CONF_STATIC_TOKEN: True,
                "ip": self._account_ip,
                "guid": guid,
                "serial": system_info["serialNumber"],
                "name": system_info["name"],
                "access_token": token.access_token,
                "bose_person_id": token.bose_person_id,
            },
            options={CONF_CHROMECAST_AUTO_ENABLE: True},
            description="static_token",
            description_placeholders={
                "valid_from": _format_time(token.valid_from),
                "valid_until": _format_time(token.valid_until),
            },
        )

    async def _async_create_local_entry(
        self, ip: str, guid: str, system_info: dict
    ) -> ConfigFlowResult:
        """Create the entry of a speaker that is controlled without the cloud."""
        if not system_info:
            return self.async_abort(reason="info_failed")

        await self.async_set_unique_id(guid)
        self._abort_if_unique_id_configured()
        if self._entry_for_guid(guid) is not None:
            return self.async_abort(reason="already_configured")

        return await self._async_ask_analytics(
            title=f"{system_info['name']}",
            data={
                CONF_LOCAL_CONTROL: True,
                "ip": ip,
                "guid": guid,
                "serial": system_info["serialNumber"],
                "name": system_info["name"],
            },
            options={CONF_CHROMECAST_AUTO_ENABLE: True},
        )

    async def _async_ask_analytics(self, **entry: Any) -> ConfigFlowResult:
        """Ask for analytics consent as the last step, then create the entry."""
        self._pending_entry = entry
        return await self.async_step_analytics()

    async def async_step_analytics(self, user_input=None) -> ConfigFlowResult:
        """Ask whether this speaker may send usage statistics (opt-in)."""
        if TYPE_CHECKING:
            assert self._pending_entry is not None

        return self.async_show_menu(
            step_id="analytics",
            menu_options=["analytics_agree", "analytics_disagree"],
            description_placeholders={
                "name": self._pending_entry["title"],
                **ANALYTICS_PLACEHOLDERS,
            },
        )

    async def async_step_analytics_agree(self, user_input=None) -> ConfigFlowResult:
        """Create the entry with analytics enabled."""
        return self._async_create_pending_entry(analytics=True)

    async def async_step_analytics_disagree(
        self, user_input=None
    ) -> ConfigFlowResult:
        """Create the entry with analytics disabled."""
        return self._async_create_pending_entry(analytics=False)

    def _async_create_pending_entry(self, analytics: bool) -> ConfigFlowResult:
        """Create the entry waiting for the analytics decision."""
        if TYPE_CHECKING:
            assert self._pending_entry is not None
        entry = self._pending_entry
        entry["options"] = {**entry.get("options", {}), CONF_ANALYTICS: analytics}
        return self.async_create_entry(**entry)

    async def async_step_account(self, user_input=None) -> ConfigFlowResult:
        """Ask for the Bose account of a speaker that rejected an empty token."""
        errors = {}

        if user_input is not None:
            self.mail = user_input["mail"]
            self.password = user_input["password"]

            if await self.hass.async_add_executor_job(
                self._login, self.mail, self.password
            ):
                try:
                    return await self._get_device_info(
                        self.mail, self.password, self._account_ip
                    )
                except AbortFlow:
                    raise
                except Exception as e:  # noqa: BLE001
                    _LOGGER.exception("Unexpected error", exc_info=e)
                    errors["base"] = "auth_failed"
            else:
                errors["base"] = self._login_error()

        return self.async_show_form(
            step_id="account",
            data_schema=vol.Schema(
                {
                    vol.Required("mail"): str,
                    vol.Required("password"): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "ip": self._account_ip or "",
                "reason": self._login_failure_reason or "",
            },
        )

    def _entry_for_guid(self, guid: str):
        """Return the entry set up for a speaker, including entries from before 1.2.3 that carry no unique id yet."""
        for entry in self._async_current_entries(include_ignore=False):
            if entry.data.get("guid") == guid:
                return entry
        return None

    def _login(self, email, password):
        """Authenticate and retrieve the control token."""
        self._login_failure_reason = None
        try:
            _LOGGER.debug("Starting login process for %s", email)
            self._auth = BoseAuth()
            result = self._auth.getControlToken(email, password, forceNew=True)
        except Exception as err:
            _LOGGER.exception("Failed to get control token for %s", email)
            self._login_failure_reason = str(err).replace(email, "<email>") or None
            return None
        else:
            _LOGGER.info("Login successful for %s", email)
            _LOGGER.debug(
                "Login result keys: %s", list(result.keys()) if result else None
            )
            return result

    def _login_error(self) -> str:
        """Return the form error for a failed login."""
        return "login_failed" if self._login_failure_reason else "auth_failed"

    async def _get_device_info(self, mail, password, ip):
        """Get the device info."""
        if self._auth is None:
            return self.async_abort(reason="auth_failed")

        try:
            guid, system_info = await async_fetch_speaker_info(self._auth, ip)
        except TimeoutError:
            _LOGGER.error(
                "The speaker at %s did not answer within %s seconds",
                ip,
                CONNECT_TIMEOUT,
            )
            return self.async_abort(reason="connect_failed")
        except Exception as e:  # noqa: BLE001
            _LOGGER.exception("Failed to get system info", exc_info=e)
            return self.async_abort(reason="connect_failed")

        if not system_info:
            return self.async_abort(reason="info_failed")

        await self.async_set_unique_id(guid)
        self._abort_if_unique_id_configured()
        if self._entry_for_guid(guid) is not None:
            return self.async_abort(reason="already_configured")

        if self._auth is None:
            return self.async_abort(reason="auth_failed")

        tokens = self._auth.getCachedToken()
        azure_refresh_token = self._auth.get_azure_refresh_token()

        _LOGGER.debug(
            "Cached token keys from initial setup: %s",
            list(tokens.keys()) if tokens else None,
        )

        # Check for both possible key names (API inconsistency)
        bose_person_id = (
            tokens.get("bosePersonID") or tokens.get("bose_person_id")
            if tokens
            else None
        )

        if (
            tokens is None
            or bose_person_id is None
            or tokens.get("access_token") is None
            or tokens.get("refresh_token") is None
            or azure_refresh_token is None
        ):
            _LOGGER.error(
                "Token validation failed during initial setup - bose_person_id: %s, has_access: %s, has_refresh: %s, has_azure_refresh: %s",
                bose_person_id is not None,
                tokens.get("access_token") is not None if tokens else False,
                tokens.get("refresh_token") is not None if tokens else False,
                azure_refresh_token is not None,
            )
            return self.async_abort(reason="auth_failed")

        return await self._async_ask_analytics(
            title=f"{system_info['name']}",
            data={
                "mail": self.mail,
                "ip": ip,
                "bose_person_id": bose_person_id,
                "access_token": tokens.get("access_token"),
                "refresh_token": tokens.get("refresh_token"),
                "azure_refresh_token": azure_refresh_token,
                "guid": guid,
                "serial": system_info["serialNumber"],
                "name": system_info["name"],
            },
            options={CONF_CHROMECAST_AUTO_ENABLE: True},
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle zeroconf discovery."""
        _LOGGER.debug("Zeroconf discovery info: %s", discovery_info)

        guid = discovery_info.properties.get("GUID")
        if not guid:
            return self.async_abort(reason="no_guid")

        await self.async_set_unique_id(guid)
        self._abort_if_unique_id_configured(updates={"ip": discovery_info.host})
        if self._entry_for_guid(guid) is not None:
            return self.async_abort(reason="already_configured")

        self._discovered_device = {
            "ip": discovery_info.host,
            "guid": guid,
            "name": discovery_info.name.split(".")[0],
        }

        self.context["title_placeholders"] = {"name": self._discovered_device["name"]}
        return await self._async_probe_zeroconf()

    async def _async_probe_zeroconf(
        self, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Continue with what the discovered speaker needs to be controlled.

        The errors are shown if it still cannot be reached.
        """
        if TYPE_CHECKING:
            assert self._discovered_device is not None

        ip = self._discovered_device["ip"]
        try:
            self._local_identity = await async_probe_local_control(ip)
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "Could not check whether %s accepts an empty token", ip, exc_info=True
            )
            if not await async_is_reachable(ip):
                return self.async_show_form(
                    step_id="zeroconf_unreachable",
                    errors=errors or {},
                    description_placeholders={
                        "name": self._discovered_device["name"],
                        "ip": ip,
                        "help_url": TROUBLESHOOTING_URL,
                    },
                )
            # Asking for the account still lets the user set it up.
        if self._local_identity is not None:
            return await self.async_step_zeroconf_confirm_local()

        self._account_ip = ip
        return await self.async_step_auth_method()

    async def async_step_zeroconf_unreachable(
        self, user_input=None
    ) -> ConfigFlowResult:
        """Try again to reach a discovered speaker."""
        return await self._async_probe_zeroconf({"base": "cannot_connect"})

    async def async_step_zeroconf_confirm_local(
        self, user_input=None
    ) -> ConfigFlowResult:
        """Confirm a discovered speaker that is controlled without the cloud."""
        if TYPE_CHECKING:
            assert self._discovered_device is not None
            assert self._local_identity is not None

        if user_input is not None:
            return await self._async_create_local_entry(
                self._discovered_device["ip"], *self._local_identity
            )

        self._set_confirm_only()
        return self.async_show_form(
            step_id="zeroconf_confirm_local",
            description_placeholders={
                "name": self._discovered_device["name"],
                "ip": self._discovered_device["ip"],
            },
        )

    async def async_step_zeroconf_confirm(self, user_input=None) -> ConfigFlowResult:
        """Handle zeroconf confirmation step."""
        errors = {}

        if user_input is not None:
            self.mail = user_input["mail"]
            self.password = user_input["password"]

            login_response = await self.hass.async_add_executor_job(
                self._login, self.mail, self.password
            )

            if login_response:
                try:
                    return await self._get_device_info(
                        self.mail, self.password, self._discovered_device["ip"]
                    )
                except AbortFlow:
                    raise
                except Exception as e:  # noqa: BLE001
                    _LOGGER.exception("Unexpected error", exc_info=e)
                    errors["base"] = "auth_failed"
            else:
                errors["base"] = self._login_error()

        data_schema = vol.Schema(
            {
                vol.Required("mail"): str,
                vol.Required("password"): str,
            }
        )

        return self.async_show_form(
            step_id="zeroconf_confirm",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "name": self._discovered_device["name"],
                "ip": self._discovered_device["ip"],
                "reason": self._login_failure_reason or "",
            },
        )

    async def async_step_reauth(self, entry_data) -> ConfigFlowResult:
        """Handle reauthentication request."""
        _LOGGER.info("Starting reauthentication flow")
        entry_id = self.context.get("entry_id")
        _LOGGER.debug("Reauth entry_id from context: %s", entry_id)
        if entry_id:
            self._reauth_entry = self.hass.config_entries.async_get_entry(entry_id)
            if self._reauth_entry:
                _LOGGER.info(
                    "Reauthentication for device: %s (mail: %s)",
                    self._reauth_entry.data.get("name"),
                    self._reauth_entry.data.get("mail"),
                )
            else:
                _LOGGER.error("Could not find config entry with id: %s", entry_id)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None) -> ConfigFlowResult:
        """Handle reauthentication confirmation."""
        errors = {}

        if self._reauth_entry is None:
            _LOGGER.error("Reauth entry is None, aborting")
            return self.async_abort(reason="reauth_failed")

        if user_input is not None:
            mail = user_input["mail"]
            password = user_input["password"]
            _LOGGER.info("Attempting reauth login for mail: %s", mail)

            login_response = await self.hass.async_add_executor_job(
                self._login, mail, password
            )
            _LOGGER.debug("Login response received: %s", login_response is not None)

            if login_response and self._auth is not None:
                _LOGGER.debug("Login successful, retrieving cached tokens")
                tokens = self._auth.getCachedToken()
                azure_refresh_token = self._auth.get_azure_refresh_token()

                _LOGGER.debug(
                    "Cached token keys: %s", list(tokens.keys()) if tokens else None
                )
                _LOGGER.debug(
                    "Cached tokens retrieved: %s",
                    {
                        "has_tokens": tokens is not None,
                        "has_bosePersonID": tokens.get("bosePersonID") is not None
                        if tokens
                        else False,
                        "has_bose_person_id": tokens.get("bose_person_id") is not None
                        if tokens
                        else False,
                        "has_access_token": tokens.get("access_token") is not None
                        if tokens
                        else False,
                        "has_refresh_token": tokens.get("refresh_token") is not None
                        if tokens
                        else False,
                        "has_azure_refresh_token": azure_refresh_token is not None,
                    },
                )

                # Check for both possible key names
                bose_person_id = (
                    tokens.get("bosePersonID") or tokens.get("bose_person_id")
                    if tokens
                    else None
                )

                if (
                    tokens is None
                    or bose_person_id is None
                    or tokens.get("access_token") is None
                    or tokens.get("refresh_token") is None
                    or azure_refresh_token is None
                ):
                    _LOGGER.error("Token validation failed - missing required tokens")
                    errors["base"] = "auth_failed"
                else:
                    old_person_id = self._reauth_entry.data.get("bose_person_id")
                    new_person_id = bose_person_id
                    _LOGGER.debug(
                        "Comparing person IDs - old: %s, new: %s",
                        old_person_id,
                        new_person_id,
                    )

                    if old_person_id and new_person_id != old_person_id:
                        _LOGGER.warning(
                            "Account mismatch - old: %s, new: %s",
                            old_person_id,
                            new_person_id,
                        )
                        return self.async_abort(reason="wrong_account")

                    _LOGGER.info("Reauthentication successful, updating config entry")
                    return self.async_update_reload_and_abort(
                        self._reauth_entry,
                        data={
                            **self._reauth_entry.data,
                            CONF_LOCAL_CONTROL: False,
                            "mail": mail,
                            "access_token": tokens.get("access_token"),
                            "refresh_token": tokens.get("refresh_token"),
                            "azure_refresh_token": azure_refresh_token,
                            "bose_person_id": bose_person_id,
                        },
                    )
            else:
                _LOGGER.error(
                    "Login failed - response: %s, auth: %s",
                    login_response is not None,
                    self._auth is not None,
                )
                errors["base"] = self._login_error()

        data_schema = vol.Schema(
            {
                vol.Required("mail", default=self._reauth_entry.data.get("mail")): str,
                vol.Required("password"): str,
            }
        )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "device_name": self._reauth_entry.data.get("name", "Bose Device"),
                "reason": self._login_failure_reason or "",
            },
        )


class BoseOptionsFlowHandler(OptionsFlow):
    """Handle options flow for the Bose integration."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self._original_sources: list[str] = []
        self._selected_source: str | None = None

    def _async_save_options(self, options: dict[str, Any]) -> None:
        """Store the options and tell the media player about them."""
        if self.hass.config_entries.async_update_entry(
            self.config_entry, options=options
        ):
            async_dispatcher_send(
                self.hass, SIGNAL_OPTIONS_UPDATED.format(self.config_entry.entry_id)
            )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show main configuration menu."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["source_settings", "connectivity_settings", "analytics"],
        )

    async def async_step_source_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select which source to configure."""
        if user_input is not None:
            if user_input.get("source") == "__back__":
                return await self.async_step_init()
            self._selected_source = user_input["source"]
            return await self.async_step_configure_source()

        try:
            media_player = self.hass.data[DOMAIN]["media_entities"].get(
                self.config_entry.data.get("guid")
            )

            if media_player:
                self._original_sources = media_player.get_original_sources()
            else:
                _LOGGER.warning("Media player not found for options flow")
                self._original_sources = []

        except (KeyError, AttributeError) as err:
            _LOGGER.error("Failed to get available sources: %s", err)
            self._original_sources = []

        filtered_sources = [
            source
            for source in self._original_sources
            if not source.startswith("Bluetooth:")
            and source != "Chromecast built-in"
            and not source.startswith("Spotify:")
        ]

        if not filtered_sources:
            return self.async_abort(reason="no_sources_available")

        current_options = self.config_entry.options
        source_options = {}
        for source in filtered_sources:
            rename_key = f"rename_{source.replace(' ', '_').replace(':', '_')}"
            custom_name = current_options.get(rename_key)
            if custom_name:
                display_name = f"{source} ({custom_name})"
            else:
                display_name = source
            source_options[source] = display_name

        data_schema = vol.Schema(
            {
                vol.Required("source"): vol.In(source_options),
            }
        )

        return self.async_show_form(
            step_id="source_settings",
            data_schema=data_schema,
            last_step=False,
        )

    async def async_step_configure_source(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure rename and linked media player for selected source."""
        if not self._selected_source:
            return await self.async_step_source_settings()

        if user_input is not None:
            current_options = dict(self.config_entry.options)

            source_key = f"linked_player_{self._selected_source.replace(' ', '_').replace(':', '_')}"
            rename_key = (
                f"rename_{self._selected_source.replace(' ', '_').replace(':', '_')}"
            )

            if user_input.get("rename"):
                current_options[rename_key] = user_input["rename"]
            elif rename_key in current_options:
                del current_options[rename_key]

            if user_input.get("linked_player"):
                current_options[source_key] = user_input["linked_player"]
            elif source_key in current_options:
                del current_options[source_key]

            self._async_save_options(current_options)
            return await self.async_step_init()

        current_options = self.config_entry.options
        source_key = (
            f"linked_player_{self._selected_source.replace(' ', '_').replace(':', '_')}"
        )
        rename_key = (
            f"rename_{self._selected_source.replace(' ', '_').replace(':', '_')}"
        )

        current_linked_value = current_options.get(source_key)
        current_rename_value = current_options.get(rename_key, "")

        data_schema = vol.Schema(
            {
                vol.Optional(
                    "rename",
                    description={"suggested_value": current_rename_value},
                ): selector.TextSelector(
                    selector.TextSelectorConfig(
                        type=selector.TextSelectorType.TEXT,
                    )
                ),
                vol.Optional(
                    "linked_player",
                    description={"suggested_value": current_linked_value},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain="media_player",
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="configure_source",
            data_schema=data_schema,
            description_placeholders={"source_name": self._selected_source},
            last_step=False,
        )

    async def async_step_connectivity_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure connectivity settings."""
        if user_input is not None:
            current_options = dict(self.config_entry.options)
            current_options[CONF_CHROMECAST_AUTO_ENABLE] = user_input.get(
                CONF_CHROMECAST_AUTO_ENABLE, True
            )
            self._async_save_options(current_options)
            return await self.async_step_init()

        current_options = self.config_entry.options
        current_chromecast_setting = current_options.get(
            CONF_CHROMECAST_AUTO_ENABLE, True
        )

        data_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_CHROMECAST_AUTO_ENABLE,
                    default=current_chromecast_setting,
                ): selector.BooleanSelector(),
            }
        )

        return self.async_show_form(
            step_id="connectivity_settings",
            data_schema=data_schema,
            last_step=False,
        )

    async def async_step_analytics(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enable or disable usage statistics."""
        if user_input is not None:
            current_options = dict(self.config_entry.options)
            current_options[CONF_ANALYTICS] = user_input.get(
                CONF_ANALYTICS, DEFAULT_ANALYTICS
            )
            self._async_save_options(current_options)
            return await self.async_step_init()

        data_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_ANALYTICS,
                    default=self.config_entry.options.get(
                        CONF_ANALYTICS, DEFAULT_ANALYTICS
                    ),
                ): selector.BooleanSelector(),
            }
        )

        return self.async_show_form(
            step_id="analytics",
            data_schema=data_schema,
            description_placeholders=ANALYTICS_PLACEHOLDERS,
            last_step=False,
        )

    async def async_step_complete_setup(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Complete the initial setup."""
        return self.async_create_entry(title="", data=self.config_entry.options)

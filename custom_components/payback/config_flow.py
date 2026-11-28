"""Config flow for the PAYBACK integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from .api import (
    PaybackAccount,
    PaybackAuthError,
    PaybackClient,
    PaybackError,
    PaybackWafError,
    normalize_cookie_header,
)
from .const import (
    CONF_AUTO_ACTIVATE,
    CONF_PASSWORD,
    CONF_SESSION_COOKIE,
    CONF_UPDATE_INTERVAL,
    CONF_USERNAME,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    MAX_UPDATE_INTERVAL,
    MIN_UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


def _normalize_cookie(raw: str) -> str:
    cookies = normalize_cookie_header(raw)
    if not cookies:
        return ""
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def _auth_fields(defaults: dict[str, Any]) -> dict[Any, Any]:
    """Credentials and cookie fields, shared by setup, reauth and options."""
    return {
        vol.Optional(
            CONF_USERNAME, default=defaults.get(CONF_USERNAME, "")
        ): selector.TextSelector(),
        vol.Optional(CONF_PASSWORD, default=""): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        ),
        vol.Optional(
            CONF_SESSION_COOKIE, default=defaults.get(CONF_SESSION_COOKIE, "")
        ): selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
    }


def _user_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    defaults = defaults or {}
    return vol.Schema(
        {
            **_auth_fields(defaults),
            vol.Optional(
                CONF_UPDATE_INTERVAL,
                default=defaults.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=MIN_UPDATE_INTERVAL,
                    max=MAX_UPDATE_INTERVAL,
                    step=5,
                    unit_of_measurement="min",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_AUTO_ACTIVATE,
                default=defaults.get(CONF_AUTO_ACTIVATE, False),
            ): selector.BooleanSelector(),
        }
    )


def _merged_auth(
    user_input: dict[str, Any], existing: dict[str, Any]
) -> tuple[str, str, str]:
    """Combine submitted values with the stored ones.

    An empty password field keeps the stored password, so the options flow can
    change settings without retyping it.
    """
    cookie = _normalize_cookie(user_input.get(CONF_SESSION_COOKIE, "")) or str(
        existing.get(CONF_SESSION_COOKIE) or ""
    )
    username = str(
        user_input.get(CONF_USERNAME) or existing.get(CONF_USERNAME) or ""
    ).strip()
    password = str(
        user_input.get(CONF_PASSWORD) or existing.get(CONF_PASSWORD) or ""
    ).strip()
    return cookie, username, password


async def _async_try_login(
    hass: HomeAssistant, cookie: str, username: str, password: str
) -> tuple[dict[str, str], PaybackAccount | None]:
    """Validate the given credentials or cookie against PAYBACK.

    Shared by the setup, reauth and options flows.
    """
    errors: dict[str, str] = {}
    account: PaybackAccount | None = None

    try:
        client = PaybackClient(
            session_cookie=cookie or None,
            username=username or None,
            password=password or None,
        )
        account = await hass.async_add_executor_job(client.fetch_account)
    except PaybackAuthError:
        errors["base"] = "invalid_auth"
    except PaybackWafError:
        errors["base"] = "waf_blocked"
    except PaybackError:
        errors["base"] = "cannot_connect"

    return errors, account


class PaybackConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for PAYBACK."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            cookie, username, password = _merged_auth(user_input, {})
            if not cookie and not (username and password):
                errors["base"] = "missing_auth"
            else:
                errors, account = await _async_try_login(
                    self.hass, cookie, username, password
                )
                if not errors and account is not None:
                    unique_id = (
                        account.card_number or account.customer_name or username
                    )
                    if unique_id:
                        await self.async_set_unique_id(str(unique_id))
                        self._abort_if_unique_id_configured()

                    title = "PAYBACK"
                    if account.customer_name:
                        title = f"PAYBACK ({account.customer_name})"
                    elif username:
                        title = f"PAYBACK ({username})"

                    auth_data = {
                        CONF_SESSION_COOKIE: cookie,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    }
                    return self.async_create_entry(
                        title=title,
                        data=auth_data,
                        options={
                            CONF_UPDATE_INTERVAL: user_input[CONF_UPDATE_INTERVAL],
                            CONF_AUTO_ACTIVATE: user_input[CONF_AUTO_ACTIVATE],
                            **auth_data,
                        },
                    )

        return self.async_show_form(
            step_id="user",
            data_schema=_user_schema(user_input),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle an expired session cookie or rejected password."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        existing = {**entry.data, **entry.options} if entry is not None else {}

        if user_input is not None:
            cookie, username, password = _merged_auth(user_input, existing)
            if not cookie and not (username and password):
                errors["base"] = "missing_auth"
            else:
                errors, _account = await _async_try_login(
                    self.hass, cookie, username, password
                )
                if not errors:
                    if entry is not None:
                        auth_data = {
                            CONF_SESSION_COOKIE: cookie,
                            CONF_USERNAME: username,
                            CONF_PASSWORD: password,
                        }
                        self.hass.config_entries.async_update_entry(
                            entry,
                            data={**entry.data, **auth_data},
                            options={**entry.options, **auth_data},
                        )
                    return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(_auth_fields(existing)),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return PaybackOptionsFlow()


class PaybackOptionsFlow(OptionsFlow):
    """Options for the PAYBACK integration."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self.config_entry
        config = {**entry.data, **entry.options}

        if user_input is not None:
            cookie, username, password = _merged_auth(user_input, config)
            if not cookie and not (username and password):
                errors["base"] = "missing_auth"
            else:
                errors, _account = await _async_try_login(
                    self.hass, cookie, username, password
                )
                if not errors:
                    return self.async_create_entry(
                        title="",
                        data={
                            CONF_SESSION_COOKIE: cookie,
                            CONF_USERNAME: username,
                            CONF_PASSWORD: password,
                            CONF_UPDATE_INTERVAL: user_input[CONF_UPDATE_INTERVAL],
                            CONF_AUTO_ACTIVATE: user_input[CONF_AUTO_ACTIVATE],
                        },
                    )

        return self.async_show_form(
            step_id="init",
            data_schema=_user_schema(config),
            errors=errors,
        )

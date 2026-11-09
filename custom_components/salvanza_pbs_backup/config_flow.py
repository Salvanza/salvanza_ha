"""Config flow: connect to a PBS datastore, pinning its certificate when it is self-signed."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_AUTH_ID,
    CONF_BACKUP_ID,
    CONF_DATASTORE,
    CONF_FINGERPRINT,
    CONF_HOST,
    CONF_NAMESPACE,
    CONF_PORT,
    CONF_SECRET,
    DEFAULT_PORT,
    DOMAIN,
)
from .pbs_client import (
    PbsAuthError,
    PbsClient,
    PbsConfig,
    PbsError,
    PbsNotFound,
    fetch_fingerprint,
)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", text.lower()).strip("-") or "homeassistant"


class SalvanzaPbsConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._fingerprint: str | None = None
        self._mode = "user"  # user, reauth or reconfigure

    async def _try(self, data: Mapping[str, Any], fingerprint: str | None, verify: bool) -> str | None:
        cfg = PbsConfig(
            host=data[CONF_HOST],
            port=data[CONF_PORT],
            datastore=data[CONF_DATASTORE],
            auth_id=data[CONF_AUTH_ID],
            secret=data[CONF_SECRET],
            fingerprint=fingerprint,
            namespace=data.get(CONF_NAMESPACE, ""),
            backup_id=data[CONF_BACKUP_ID],
            verify_tls=verify,
        )
        try:
            await PbsClient(cfg, async_get_clientsession(self.hass)).test_connection()
        except PbsAuthError:
            return "invalid_auth"
        except PbsNotFound:
            return "not_found"
        except (PbsError, OSError):
            return "cannot_connect"
        return None

    async def _finish(self, data: dict[str, Any]) -> ConfigFlowResult:
        if self._mode == "reauth":
            return self.async_update_reload_and_abort(self._get_reauth_entry(), data_updates=data)
        if self._mode == "reconfigure":
            return self.async_update_reload_and_abort(self._get_reconfigure_entry(), data_updates=data)
        return self.async_create_entry(title=f"PBS {data[CONF_HOST]}/{data[CONF_DATASTORE]}", data=data)

    async def _connect_or_pin(self, data: dict[str, Any], errors: dict[str, str]) -> ConfigFlowResult | None:
        """Try the connection; a self-signed certificate leads to the fingerprint step."""
        # A certificate the system trusts needs no pin.
        err = await self._try(data, None, True)
        if err is None:
            return await self._finish({**data, CONF_FINGERPRINT: None})
        if err in ("invalid_auth", "not_found"):
            # the server was reached over a trusted certificate: the details are wrong, not the trust
            errors["base"] = err
            return None
        try:
            self._fingerprint = await fetch_fingerprint(data[CONF_HOST], data[CONF_PORT])
        except OSError:
            errors["base"] = "cannot_connect"
            return None
        self._data = data
        return await self.async_step_fingerprint()

    # ---- first setup ----------------------------------------------------------

    def _user_schema(self, defaults: Mapping[str, Any] | None = None) -> vol.Schema:
        d = defaults or {}
        return vol.Schema(
            {
                vol.Required(CONF_HOST, default=d.get(CONF_HOST, vol.UNDEFINED)): str,
                vol.Required(CONF_PORT, default=d.get(CONF_PORT, DEFAULT_PORT)): int,
                vol.Required(CONF_DATASTORE, default=d.get(CONF_DATASTORE, vol.UNDEFINED)): str,
                vol.Optional(CONF_NAMESPACE, default=d.get(CONF_NAMESPACE, "")): str,
                vol.Required(CONF_AUTH_ID, default=d.get(CONF_AUTH_ID, vol.UNDEFINED)): str,
                vol.Required(CONF_SECRET): str,
                vol.Optional(
                    CONF_BACKUP_ID, default=d.get(CONF_BACKUP_ID, _slug(self.hass.config.location_name))
                ): str,
            }
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data = dict(user_input)
            data[CONF_NAMESPACE] = (data.get(CONF_NAMESPACE) or "").strip("/ ")
            data[CONF_BACKUP_ID] = _slug(data.get(CONF_BACKUP_ID) or self.hass.config.location_name)
            await self.async_set_unique_id(
                f"{data[CONF_HOST]}:{data[CONF_PORT]}/{data[CONF_DATASTORE]}/{data[CONF_NAMESPACE]}/{data[CONF_BACKUP_ID]}"
            )
            self._abort_if_unique_id_configured()
            result = await self._connect_or_pin(data, errors)
            if result is not None:
                return result
        return self.async_show_form(step_id="user", data_schema=self._user_schema(user_input), errors=errors)

    async def async_step_fingerprint(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            err = await self._try(self._data, self._fingerprint, False)
            if err is None:
                return await self._finish({**self._data, CONF_FINGERPRINT: self._fingerprint})
            errors["base"] = err
        return self.async_show_form(
            step_id="fingerprint",
            data_schema=vol.Schema({}),
            description_placeholders={"fingerprint": self._fingerprint or ""},
            errors=errors,
        )

    # ---- the token was refused: ask for a new one -------------------------------

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        self._mode = "reauth"
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**entry.data, CONF_AUTH_ID: user_input[CONF_AUTH_ID], CONF_SECRET: user_input[CONF_SECRET]}
            err = await self._try(data, entry.data.get(CONF_FINGERPRINT) or None, True)
            if err is None:
                return self.async_update_reload_and_abort(entry, data_updates=data)
            errors["base"] = err
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_AUTH_ID, default=entry.data[CONF_AUTH_ID]): str,
                    vol.Required(CONF_SECRET): str,
                }
            ),
            description_placeholders={"host": entry.data[CONF_HOST], "datastore": entry.data[CONF_DATASTORE]},
            errors=errors,
        )

    # ---- change address or token later ------------------------------------------

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._mode = "reconfigure"
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**entry.data, **user_input}
            result = await self._connect_or_pin(data, errors)
            if result is not None:
                return result
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=entry.data[CONF_HOST]): str,
                    vol.Required(CONF_PORT, default=entry.data[CONF_PORT]): int,
                    vol.Required(CONF_AUTH_ID, default=entry.data[CONF_AUTH_ID]): str,
                    vol.Required(CONF_SECRET): str,
                }
            ),
            errors=errors,
        )

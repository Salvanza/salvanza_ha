"""Config flow: connect to a PBS datastore, pinning its certificate when it is self-signed."""

from __future__ import annotations

import re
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
from .pbs_client import PbsAuthError, PbsClient, PbsConfig, PbsError, fetch_fingerprint


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", text.lower()).strip("-") or "homeassistant"


class SalvanzaPbsConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._fingerprint: str | None = None

    async def _try(self, data: dict[str, Any], fingerprint: str | None, verify: bool) -> str | None:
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
        except (PbsError, OSError):
            return "cannot_connect"
        return None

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
            # A certificate the system trusts needs no pin.
            err = await self._try(data, None, True)
            if err is None:
                return self.async_create_entry(title=f"PBS {data[CONF_HOST]}/{data[CONF_DATASTORE]}", data=data)
            try:
                self._fingerprint = await fetch_fingerprint(data[CONF_HOST], data[CONF_PORT])
            except OSError:
                errors["base"] = "cannot_connect"
            else:
                self._data = data
                return await self.async_step_fingerprint()
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
                vol.Required(CONF_DATASTORE): str,
                vol.Optional(CONF_NAMESPACE, default=""): str,
                vol.Required(CONF_AUTH_ID): str,
                vol.Required(CONF_SECRET): str,
                vol.Optional(CONF_BACKUP_ID, default=_slug(self.hass.config.location_name)): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_fingerprint(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            err = await self._try(self._data, self._fingerprint, False)
            if err is None:
                data = {**self._data, CONF_FINGERPRINT: self._fingerprint}
                return self.async_create_entry(
                    title=f"PBS {data[CONF_HOST]}/{data[CONF_DATASTORE]}", data=data
                )
            errors["base"] = err
        return self.async_show_form(
            step_id="fingerprint",
            data_schema=vol.Schema({}),
            description_placeholders={"fingerprint": self._fingerprint or ""},
            errors=errors,
        )

"""Config flow and options flow for HA Multi MCP Bridge."""

from __future__ import annotations

from typing import Any

import probatio
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback

from .const import CONF_ALLOW_FILE_EDITS, DEFAULT_ALLOW_FILE_EDITS, DOMAIN


class HaMultiBridgeConfigFlow(ConfigFlow, domain=DOMAIN):
    """UI-only single-instance config flow for HA Multi MCP Bridge."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial setup step."""
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")

        if user_input is not None:
            allow_file_edits = bool(
                user_input.get(CONF_ALLOW_FILE_EDITS, DEFAULT_ALLOW_FILE_EDITS)
            )
            return self.async_create_entry(
                title="HA Multi MCP Bridge",
                data={},
                options={CONF_ALLOW_FILE_EDITS: allow_file_edits},
            )

        schema = probatio.Schema(
            {
                probatio.Optional(
                    CONF_ALLOW_FILE_EDITS,
                    default=DEFAULT_ALLOW_FILE_EDITS,
                ): bool,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HaMultiBridgeOptionsFlow:
        """Return the options flow handler."""
        return HaMultiBridgeOptionsFlow()


class HaMultiBridgeOptionsFlow(OptionsFlow):
    """Options flow for toggling allow_file_edits."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage HA Multi MCP Bridge options."""
        if user_input is not None:
            allow_file_edits = bool(
                user_input.get(CONF_ALLOW_FILE_EDITS, DEFAULT_ALLOW_FILE_EDITS)
            )
            return self.async_create_entry(
                title="",
                data={CONF_ALLOW_FILE_EDITS: allow_file_edits},
            )

        current_allow = bool(
            self.config_entry.options.get(
                CONF_ALLOW_FILE_EDITS,
                DEFAULT_ALLOW_FILE_EDITS,
            )
        )
        schema = probatio.Schema(
            {
                probatio.Optional(
                    CONF_ALLOW_FILE_EDITS,
                    default=current_allow,
                ): bool,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

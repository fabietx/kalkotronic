"""Servizi dell'integrazione Kalkotronic."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from .client import PAGE_HOME
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

SERVICE_UPDATE_DATETIME = "update_datetime"


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Registra i servizi dell'integrazione."""

    async def handle_update_datetime(call: ServiceCall) -> ServiceResponse:
        entries = [
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.state is ConfigEntryState.LOADED
        ]
        if not entries:
            raise ServiceValidationError("Nessun dispositivo Kalkotronic attivo")

        errors: list[str] = []
        devices: list[dict[str, Any]] = []
        for entry in entries:
            client = entry.runtime_data.client
            coordinators = entry.runtime_data.coordinators
            try:
                # Ora nel fuso configurato in Home Assistant, non in quello del sistema
                result = await client.sync_datetime(dt_util.now)
            except Exception as err:  # noqa: BLE001
                errors.append(f"{client.host}: {err}")
                continue

            seen = result.device_datetime
            devices.append(
                {
                    "host": client.host,
                    "verified": result.verified,
                    "attempts": result.attempts,
                    "device_datetime": seen.isoformat() if seen else None,
                }
            )
            if result.verified is False:
                shown = seen.strftime("%d.%m.%Y %H:%M") if seen else "non leggibile"
                errors.append(
                    f"{client.host}: orario non confermato dopo {result.attempts} "
                    f"tentativi (il dispositivo segna {shown})"
                )
            else:
                _LOGGER.info(
                    "Orario aggiornato su %s%s",
                    client.host,
                    "" if result.verified else " (non verificato)",
                )
            # Rilegge subito stato e System Problem: con la data corretta la
            # centralina esce dalla protezione
            client.force_page(PAGE_HOME)
            await coordinators.fast.async_request_refresh()

        if errors:
            raise HomeAssistantError(
                "Sincronizzazione orario non riuscita: " + "; ".join(errors)
            )
        return {"devices": devices} if call.return_response else None

    hass.services.async_register(
        DOMAIN,
        SERVICE_UPDATE_DATETIME,
        handle_update_datetime,
        supports_response=SupportsResponse.OPTIONAL,
    )

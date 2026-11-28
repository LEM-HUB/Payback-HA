"""The PAYBACK integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError

from .api import PaybackError
from .const import DOMAIN, PLATFORMS, SERVICE_ACTIVATE_ALL
from .coordinator import PaybackCoordinator

_LOGGER = logging.getLogger(__name__)

SERVICE_SCHEMA = vol.Schema(
    {vol.Optional("config_entry_id"): str}
)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register the integration wide service."""

    async def async_activate_all(call: ServiceCall) -> dict[str, Any]:
        entry_id = call.data.get("config_entry_id")
        coordinators: list[PaybackCoordinator] = []
        for key, coordinator in hass.data.get(DOMAIN, {}).items():
            if entry_id and key != entry_id:
                continue
            coordinators.append(coordinator)

        if not coordinators:
            raise HomeAssistantError("No PAYBACK account is configured")

        results: list[dict[str, Any]] = []
        for coordinator in coordinators:
            pending = [
                coupon
                for coupon in coordinator.data.coupons
                if not coupon.activated
            ] if coordinator.data else []

            try:
                activated, failed = await coordinator.async_activate_coupons(pending)
            except PaybackError as err:
                raise HomeAssistantError(
                    f"Could not activate PAYBACK coupons: {err}"
                ) from err
            results.append(
                {
                    "entry_id": coordinator.config_entry.entry_id,
                    "activated": len(activated),
                    "failed": len(failed),
                    "already_active": len(coordinator.data.coupons) - len(pending)
                    if coordinator.data
                    else 0,
                }
            )

        return {"accounts": results} if entry_id is None else results[0]

    hass.services.async_register(
        DOMAIN,
        SERVICE_ACTIVATE_ALL,
        async_activate_all,
        schema=SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up PAYBACK from a config entry."""
    coordinator = PaybackCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unloaded


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)

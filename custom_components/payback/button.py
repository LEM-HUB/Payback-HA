"""Button platform for the PAYBACK integration."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import PaybackError
from .const import DOMAIN
from .coordinator import PaybackCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the PAYBACK button."""
    coordinator: PaybackCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ActivateCouponsButton(coordinator)])


class ActivateCouponsButton(CoordinatorEntity[PaybackCoordinator], ButtonEntity):
    """Activate every coupon that is not active yet."""

    _attr_has_entity_name = False
    _attr_name = "PAYBACK Alle Coupons aktivieren"
    _attr_icon = "mdi:ticket-confirmation"

    def __init__(self, coordinator: PaybackCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_activate_all_coupons"
        device_name = "PAYBACK"
        if coordinator.data and coordinator.data.card_number:
            device_name = f"PAYBACK ({coordinator.data.card_number})"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.config_entry.entry_id)},
            name=device_name,
            manufacturer="PAYBACK",
            model="PAYBACK Konto",
            configuration_url="https://www.payback.de/coupons",
        )

    async def async_press(self) -> None:
        """Activate all open coupons."""
        data = self.coordinator.data
        if data is None:
            return

        pending = [coupon for coupon in data.coupons if not coupon.activated]
        if not pending:
            return

        try:
            await self.coordinator.async_activate_coupons(pending)
        except PaybackError as err:
            raise HomeAssistantError(f"Could not activate PAYBACK coupons: {err}") from err

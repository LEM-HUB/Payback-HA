"""Sensor platform for the PAYBACK integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PaybackCoordinator

SENSOR_NAMES = {
    "total_points": "PAYBACK Punktestand",
    "available_points": "PAYBACK Verfuegbare Punkte",
    "blocked_points": "PAYBACK Gesperrte Punkte",
    "coupons": "PAYBACK Coupons",
    "activated_coupons": "PAYBACK Aktivierte Coupons",
    "open_coupons": "PAYBACK Offene Coupons",
}

SENSORS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="total_points",
        icon="mdi:hand-coin",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="available_points",
        icon="mdi:piggy-bank-outline",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="blocked_points",
        icon="mdi:clock-outline",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="coupons",
        icon="mdi:ticket-percent-outline",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="activated_coupons",
        icon="mdi:ticket-confirmation-outline",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="open_coupons",
        icon="mdi:ticket-outline",
        state_class=SensorStateClass.MEASUREMENT,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the PAYBACK sensors."""
    coordinator: PaybackCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        PaybackSensor(coordinator, description) for description in SENSORS
    )


class PaybackSensor(CoordinatorEntity[PaybackCoordinator], SensorEntity):
    """A PAYBACK sensor."""

    _attr_has_entity_name = False
    _unrecorded_attributes = frozenset({"coupons"})

    def __init__(
        self,
        coordinator: PaybackCoordinator,
        description: SensorEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{description.key}"
        self._attr_name = SENSOR_NAMES[description.key]

        device_name = "PAYBACK"
        if coordinator.data and coordinator.data.card_number:
            device_name = f"PAYBACK ({coordinator.data.card_number})"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.config_entry.entry_id)},
            name=device_name,
            manufacturer="PAYBACK",
            model="PAYBACK Konto",
            configuration_url="https://www.payback.de/punktekonto",
        )

    @property
    def native_value(self) -> Any:
        data = self.coordinator.data
        if data is None:
            return None

        key = self.entity_description.key
        if key == "total_points":
            return data.points.total
        if key == "available_points":
            return data.points.available
        if key == "blocked_points":
            return data.points.blocked
        if key == "coupons":
            return len(data.coupons)
        if key == "activated_coupons":
            return data.activated_coupons
        if key == "open_coupons":
            return data.open_coupons
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        if data is None:
            return {}

        key = self.entity_description.key
        if key in ("total_points", "available_points", "blocked_points"):
            return {
                "card_number": data.card_number,
                "customer_name": data.customer_name,
                "points_total": data.points.total,
                "points_available": data.points.available,
                "points_blocked": data.points.blocked,
            }

        if key == "coupons":
            return {
                "coupons": [coupon.summary() for coupon in data.coupons],
                "activated": data.activated_coupons,
                "not_activated": data.open_coupons,
            }

        return {}

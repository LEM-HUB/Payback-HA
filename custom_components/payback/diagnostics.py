"""Diagnostics for the PAYBACK integration."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_PASSWORD, CONF_SESSION_COOKIE, DOMAIN

REDACTED_KEYS = frozenset({CONF_SESSION_COOKIE, CONF_PASSWORD})


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    data = coordinator.data

    return {
        "entry": {
            "title": entry.title,
            "data": {
                key: ("**REDACTED**" if key in REDACTED_KEYS else value)
                for key, value in entry.data.items()
            },
            "options": {
                key: ("**REDACTED**" if key in REDACTED_KEYS else value)
                for key, value in entry.options.items()
            },
        },
        "account": None
        if data is None
        else {
            "card_number": data.card_number,
            "customer_name": data.customer_name,
            "points": {
                "total": data.points.total,
                "available": data.points.available,
                "blocked": data.points.blocked,
            },
            "coupons": [coupon.as_dict() for coupon in data.coupons],
        },
    }

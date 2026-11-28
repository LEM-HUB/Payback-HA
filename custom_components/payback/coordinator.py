"""Data update coordinator for the PAYBACK integration."""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import storage
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    CouponButton,
    PaybackAccount,
    PaybackAuthError,
    PaybackClient,
    PaybackCoupon,
    PaybackError,
    PaybackPoints,
    PaybackWafError,
)
from .const import (
    CONF_AUTO_ACTIVATE,
    CONF_PASSWORD,
    CONF_SESSION_COOKIE,
    CONF_USERNAME,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

# Serialise every request to payback.de across all config entries.  Parallel
# requests from the same IP are the fastest way to get rate limited, so the
# lock is module wide and not per config entry.
_GLOBAL_API_LOCK = asyncio.Lock()

# Random delay before periodic polls so the requests do not form a fixed
# timing pattern.  Kept below Home Assistant's 10 second slow update warning.
JITTER_MIN_SECONDS = 4.0
JITTER_MAX_SECONDS = 9.0

# Exponential backoff: 30, 60, 120, ... minutes, capped at 12 hours.
BACKOFF_BASE_MINUTES = 30
BACKOFF_MAX_MINUTES = 12 * 60

STORE_VERSION = 1
ISSUE_CONNECTION_ERROR = "connection_error"


def _account_to_dict(account: PaybackAccount) -> dict[str, Any]:
    """Serialise an account for the persistent cache."""
    return {
        "card_number": account.card_number,
        "customer_name": account.customer_name,
        "points": {
            "total": account.points.total,
            "available": account.points.available,
            "blocked": account.points.blocked,
        },
        "coupons": [coupon.as_dict() for coupon in account.coupons],
    }


def _account_from_dict(raw: dict[str, Any]) -> PaybackAccount:
    """Rebuild an account from the persistent cache."""
    points_raw = raw.get("points")
    if not isinstance(points_raw, dict):
        points_raw = {}

    try:
        points = PaybackPoints(
            total=int(points_raw.get("total") or 0),
            available=int(points_raw.get("available") or 0),
            blocked=int(points_raw.get("blocked") or 0),
        )
    except (TypeError, ValueError):
        points = PaybackPoints()

    coupons: list[PaybackCoupon] = []
    for item in raw.get("coupons") or []:
        if not isinstance(item, dict):
            continue
        coupon_id = str(item.get("id") or "")
        if not coupon_id:
            continue

        buttons = [
            CouponButton(
                type=str(button.get("type") or ""),
                label=button.get("label"),
                action_url=button.get("action_url"),
            )
            for button in item.get("buttons") or []
            if isinstance(button, dict)
        ]

        coupons.append(
            PaybackCoupon(
                id=coupon_id,
                coupon_id=str(item.get("coupon_id") or coupon_id),
                label=str(item.get("name") or ""),
                description=str(item.get("description") or ""),
                partner=str(item.get("partner") or ""),
                partner_short_name=str(item.get("partner_short_name") or ""),
                status=str(item.get("status") or ""),
                coupon_type=str(item.get("type") or ""),
                status_label=str(item.get("status_label") or ""),
                valid_from=item.get("valid_from"),
                valid_to=item.get("valid_to"),
                buttons=buttons,
            )
        )

    return PaybackAccount(
        points=points,
        coupons=coupons,
        card_number=raw.get("card_number"),
        customer_name=raw.get("customer_name"),
    )


class PaybackCoordinator(DataUpdateCoordinator[PaybackAccount]):
    """Fetch points and coupons from PAYBACK."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        config = {**entry.data, **entry.options}
        self.client = PaybackClient(
            session_cookie=config.get(CONF_SESSION_COOKIE) or None,
            username=config.get(CONF_USERNAME) or None,
            password=config.get(CONF_PASSWORD) or None,
        )
        self.auto_activate = bool(config.get(CONF_AUTO_ACTIVATE, False))

        self._store: storage.Store = storage.Store(
            hass, STORE_VERSION, f"{DOMAIN}_{entry.entry_id}"
        )
        self._issue_id = f"{ISSUE_CONNECTION_ERROR}_{entry.entry_id}"
        self._issue_created = False
        self._backoff_until: datetime | None = None
        self._consecutive_failures = 0
        self._skip_jitter = False

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} ({entry.title})",
            update_interval=timedelta(
                minutes=int(config.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))
            ),
        )
        self.config_entry = entry

    async def _async_update_data(self) -> PaybackAccount:
        now = dt_util.utcnow()

        # While a backoff is active no request is made at all; the last known
        # data is served instead so entities keep working.
        if self._backoff_until is not None:
            if now < self._backoff_until:
                remaining = int((self._backoff_until - now).total_seconds())
                _LOGGER.warning(
                    "PAYBACK backoff active for %s seconds, serving cached data",
                    remaining,
                )
                cached = await self._async_load_cache()
                if cached is not None:
                    return cached
                raise UpdateFailed(
                    f"PAYBACK is rate limiting this account, retrying in {remaining} seconds"
                )
            self._backoff_until = None

        if self.data is not None and not self._skip_jitter:
            jitter = random.uniform(JITTER_MIN_SECONDS, JITTER_MAX_SECONDS)
            _LOGGER.debug("PAYBACK anti-ban jitter: waiting %.1f seconds", jitter)
            await asyncio.sleep(jitter)
        self._skip_jitter = False

        async with _GLOBAL_API_LOCK:
            try:
                account = await self.hass.async_add_executor_job(
                    self.client.fetch_account
                )
            except PaybackAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except PaybackWafError as err:
                return await self._async_handle_failure(
                    f"{err}. Refresh the session cookie in the integration options.",
                    now,
                )
            except PaybackError as err:
                return await self._async_handle_failure(str(err), now)

            if self.auto_activate:
                await self._async_activate_pending(account)

        self._consecutive_failures = 0
        self._backoff_until = None
        self._async_delete_issue()
        await self._async_save_cache(account)
        return account

    async def async_activate_coupons(
        self, coupons: list[PaybackCoupon], refresh: bool = True
    ) -> tuple[list[str], list[str]]:
        """Activate coupons and optionally refresh the coordinator data."""
        if not coupons:
            return [], []

        async with _GLOBAL_API_LOCK:
            activated, failed = await self.hass.async_add_executor_job(
                self.client.activate_coupons, coupons
            )

        _LOGGER.info(
            "PAYBACK coupon activation: %s activated, %s failed", len(activated), len(failed)
        )

        if activated and self.data is not None:
            activated_ids = set(activated)
            for coupon in self.data.coupons:
                if coupon.id in activated_ids:
                    coupon.status = "activated"

        if refresh:
            # A user triggered refresh should not wait for the anti-ban jitter.
            self._skip_jitter = True
            await self.async_request_refresh()

        return activated, failed

    async def _async_activate_pending(self, account: PaybackAccount) -> None:
        """Activate every coupon that is not active yet.

        Runs while the global lock is already held by ``_async_update_data``.
        """
        pending = [coupon for coupon in account.coupons if not coupon.activated]
        if not pending:
            return

        try:
            activated, failed = await self.hass.async_add_executor_job(
                self.client.activate_coupons, pending
            )
        except PaybackAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except PaybackError as err:
            _LOGGER.warning("Automatic coupon activation failed: %s", err)
            return

        _LOGGER.info(
            "PAYBACK automatic coupon activation: %s activated, %s failed",
            len(activated),
            len(failed),
        )

        activated_ids = set(activated)
        for coupon in account.coupons:
            if coupon.id in activated_ids:
                coupon.status = "activated"

    async def _async_handle_failure(
        self, message: str, now: datetime
    ) -> PaybackAccount:
        """Back off after a failed request and fall back to cached data."""
        self._consecutive_failures += 1
        backoff_minutes = min(
            BACKOFF_MAX_MINUTES,
            BACKOFF_BASE_MINUTES * 2 ** (self._consecutive_failures - 1),
        )
        self._backoff_until = now + timedelta(minutes=backoff_minutes)

        _LOGGER.error(
            "Error fetching PAYBACK data (attempt %d): %s. Backing off for %d minutes",
            self._consecutive_failures,
            message,
            backoff_minutes,
        )
        self._async_create_issue(message)

        cached = await self._async_load_cache()
        if cached is not None:
            _LOGGER.warning("Serving cached PAYBACK data during backoff")
            return cached

        raise UpdateFailed(f"{message} (backing off for {backoff_minutes} minutes)")

    def _async_create_issue(self, message: str) -> None:
        """Raise a repair issue once per outage."""
        if self._issue_created:
            return

        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_CONNECTION_ERROR,
            translation_placeholders={"error": message},
        )
        self._issue_created = True

    def _async_delete_issue(self) -> None:
        """Clear the repair issue after the next successful request."""
        if not self._issue_created:
            return

        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        self._issue_created = False

    async def _async_save_cache(self, account: PaybackAccount) -> None:
        """Persist the last successful account snapshot."""
        try:
            await self._store.async_save(_account_to_dict(account))
        except Exception as err:  # noqa: BLE001 - the cache must never break an update
            _LOGGER.debug("Could not persist PAYBACK cache: %s", err)

    async def _async_load_cache(self) -> PaybackAccount | None:
        """Load the last successful account snapshot from disk."""
        try:
            raw = await self._store.async_load()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not load PAYBACK cache: %s", err)
            return None

        if not isinstance(raw, dict):
            return None
        return _account_from_dict(raw)

"""Client for the unofficial PAYBACK web endpoints.

PAYBACK does not offer a public API.  This client talks to exactly the same
endpoints that the coupon centre on payback.de uses:

* ``GET  /punktekonto``                     - server rendered points page
* ``GET  /coupons``                         - HTML with ``csrf_token``/``rcid`` meta tags
* ``POST /couponing/api/nutshell-coupons``  - coupon list
* ``POST /couponing/api/coupon-activation`` - activate a single coupon

Two authentication methods are supported:

* the mobile app API - ``POST /pb/v1/sessions`` with e-mail/customer number
  and password, followed by a bearer token for ``GET /pb/v1/account`` and the
  coupon activation route, and
* a browser session cookie copied from a logged-in payback.de tab, which talks
  to the same coupon endpoints the coupon centre uses.

payback.de sits behind an Imperva/Incapsula WAF, so requests are made with a
TLS impersonating client (``curl_cffi``); a plain HTTP client is usually
challenged.  If the app API is blocked, a configured cookie is used instead.
"""

from __future__ import annotations

import html as html_helper
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://www.payback.de"
POINTS_PATH = "/punktekonto"
COUPONS_PATH = "/coupons"
COUPON_LIST_PATH = "/couponing/api/nutshell-coupons"
COUPON_ACTIVATE_PATH = "/couponing/api/coupon-activation"

MOBILE_LOGIN_PATH = "/pb/v1/sessions"
MOBILE_ACCOUNT_PATH = "/pb/v1/account"
MOBILE_ACTIVATE_PATH = "/pb/v1/coupons/{coupon_id}/activate"
MOBILE_CLIENT_ID = "androidapp_de"
MOBILE_USER_AGENT = "PAYBACK/8.5.0 (Android 14; Mobile; de_DE)"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
REQUEST_TIMEOUT = 30
DEFAULT_ACTIVATION_DELAY = 1.5


class PaybackError(Exception):
    """Base error for the PAYBACK client."""


class PaybackAuthError(PaybackError):
    """The session cookie is missing, expired or not logged in."""


class PaybackWafError(PaybackError):
    """The request was answered with an Imperva/Incapsula challenge."""


class PaybackApiError(PaybackError):
    """The endpoint returned an unexpected response."""


# ---------------------------------------------------------------------------
# Cookie helpers
# ---------------------------------------------------------------------------

def normalize_cookie_header(raw: str | None) -> dict[str, str]:
    """Parse a copied ``Cookie:`` header into a name -> value mapping."""
    cookies: dict[str, str] = {}
    if not raw:
        return cookies

    cleaned = raw.strip().strip('"').strip("'")
    cleaned = re.sub(r"^cookie\s*:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("\r", " ").replace("\n", " ")

    for item in cleaned.split(";"):
        part = item.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if name:
            cookies[name] = value.strip()
    return cookies


def format_cookie_header(cookies: dict[str, str]) -> str:
    """Build a ``Cookie:`` header value from a mapping."""
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def _mobile_headers() -> dict[str, str]:
    """Headers the PAYBACK app sends with every API call."""
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": MOBILE_USER_AGENT,
        "X-PAYBACK-CLIENT-ID": MOBILE_CLIENT_ID,
    }


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class PaybackPoints:
    """Points breakdown of a PAYBACK account."""

    total: int = 0
    available: int = 0
    blocked: int = 0


@dataclass(slots=True)
class CouponButton:
    """A single call to action of a coupon."""

    type: str = ""
    label: str | None = None
    action_url: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"type": self.type, "label": self.label, "action_url": self.action_url}


@dataclass(slots=True)
class PaybackCoupon:
    """A PAYBACK eCoupon."""

    id: str
    coupon_id: str = ""
    label: str = ""
    description: str = ""
    partner: str = ""
    partner_short_name: str = ""
    status: str = ""
    coupon_type: str = ""
    status_label: str = ""
    valid_from: str | None = None
    valid_to: str | None = None
    buttons: list[CouponButton] = field(default_factory=list)

    @property
    def activated(self) -> bool:
        return self.status.strip().lower() in ("activated", "active", "aktiviert")

    @property
    def name(self) -> str:
        return self.label or self.coupon_id or self.id

    def summary(self) -> dict[str, Any]:
        """Compact representation for entity attributes."""
        return {
            "id": self.id,
            "coupon_id": self.coupon_id,
            "name": self.label,
            "partner": self.partner,
            "status": self.status,
            "activated": self.activated,
            "type": self.coupon_type,
            "valid_to": self.valid_to,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "coupon_id": self.coupon_id,
            "name": self.name,
            "description": self.description,
            "partner": self.partner,
            "partner_short_name": self.partner_short_name,
            "status": self.status,
            "activated": self.activated,
            "type": self.coupon_type,
            "status_label": self.status_label,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
            "buttons": [button.as_dict() for button in self.buttons],
        }


@dataclass(slots=True)
class PaybackAccount:
    """Snapshot of a PAYBACK account."""

    points: PaybackPoints = field(default_factory=PaybackPoints)
    coupons: list[PaybackCoupon] = field(default_factory=list)
    card_number: str | None = None
    customer_name: str | None = None

    @property
    def activated_coupons(self) -> int:
        return sum(1 for coupon in self.coupons if coupon.activated)

    @property
    def open_coupons(self) -> int:
        return len(self.coupons) - self.activated_coupons


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

_JSON_SCRIPT_RE = re.compile(
    r'<script[^>]+type="application/json"[^>]*>(.*?)</script>', re.S | re.I
)
_NEXT_PUSH_RE = re.compile(
    r'self\.__next_f\.push\(\[1,\s*"((?:[^"\\]|\\.)*)"\]\)', re.S
)
_POINT_JSON_RE = re.compile(
    r'"([A-Za-z_][A-Za-z0-9_]*)"\s*:\s*"?([0-9][0-9.,]*)"?'
)
_TAG_RE = re.compile(r"<[^>]+>")

_LABEL_PATTERNS = (
    (
        "blocked",
        r"(?:Gesperrte|Vorgemerkte|Noch\s+nicht\s+verf(?:ü|ue)gbare)\s*(?:°)?\s*Punkte"
        r"[^0-9]{0,80}([0-9][0-9.,]*)",
    ),
    (
        "available",
        r"(?:Verf(?:ü|ue)gbare|Einl(?:ö|oe)sbare)\s*(?:°)?\s*Punkte"
        r"[^0-9]{0,80}([0-9][0-9.,]*)",
    ),
    (
        "total",
        r"(?:Punktestand|Gesamtpunkte|Aktueller\s+Punktestand)"
        r"[^0-9]{0,80}([0-9][0-9.,]*)",
    ),
)


def _parse_int(value: Any) -> int:
    """Parse localized numbers such as ``1.234`` or ``1,234``."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    digits = re.sub(r"[^\d-]", "", str(value))
    if not digits or digits == "-":
        return 0
    try:
        return int(digits)
    except ValueError:
        return 0


def _classify_key(key: str) -> str | None:
    """Map a JSON key to a points bucket, if it looks like one."""
    normalized = re.sub(r"[^a-z]", "", key.lower())
    if not normalized:
        return None
    if any(token in normalized for token in ("expire", "expiry", "expiring", "verfall")):
        return "expiring"
    if any(token in normalized for token in ("blocked", "pending", "locked", "gesperrt", "vorgemerkt")):
        if "point" in normalized or "punkt" in normalized:
            return "blocked"
        return None
    if any(token in normalized for token in ("available", "redeemable", "verfuegbar")):
        if "point" in normalized or "punkt" in normalized:
            return "available"
        return None
    if any(token in normalized for token in ("totalpoints", "pointstotal", "pointsbalance", "gesamtpunkt", "punktestand")):
        return "total"
    return None


def _iter_payload_strings(html: str) -> Iterable[str]:
    """Yield decoded script payloads (plain JSON and escaped RSC pushes)."""
    for match in _JSON_SCRIPT_RE.finditer(html):
        yield match.group(1)

    for match in _NEXT_PUSH_RE.finditer(html):
        try:
            yield json.loads(f'"{match.group(1)}"')
        except ValueError:
            continue


def _iter_json_payloads(html: str) -> Iterable[Any]:
    """Yield decoded JSON objects embedded in a server rendered page."""
    for text in _iter_payload_strings(html):
        try:
            yield json.loads(text)
        except (TypeError, ValueError):
            continue


def _collect_points(node: Any, values: dict[str, int]) -> None:
    """Recursively collect points values from decoded JSON."""
    if isinstance(node, dict):
        for key, value in node.items():
            bucket = _classify_key(str(key))
            if bucket == "expiring":
                continue
            if bucket and bucket not in values and isinstance(value, (int, float, str)):
                parsed = _parse_int(value)
                if parsed or str(value).strip() not in ("", "0"):
                    values[bucket] = parsed
            _collect_points(value, values)
    elif isinstance(node, list):
        for item in node:
            _collect_points(item, values)


def parse_points(html: str) -> PaybackPoints:
    """Extract total, available and blocked points from the points page."""
    values: dict[str, int] = {}

    for payload in _iter_json_payloads(html):
        _collect_points(payload, values)

    # Fall back to a raw scan of ``"someKey": 123`` pairs. The same scan runs
    # over decoded RSC push payloads, where quotes are escaped in the HTML.
    for text in (html, *_iter_payload_strings(html)):
        for key, raw_value in _POINT_JSON_RE.findall(text):
            bucket = _classify_key(key)
            if bucket and bucket != "expiring" and bucket not in values:
                values[bucket] = _parse_int(raw_value)

    if len(values) < 2:
        text = _TAG_RE.sub(" ", html)
        text = html_helper.unescape(text)
        for bucket, pattern in _LABEL_PATTERNS:
            if bucket in values:
                continue
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                values[bucket] = _parse_int(match.group(1))

    if not values:
        raise PaybackApiError("Could not find any points information on the points page")

    total = values.get("total")
    available = values.get("available", 0)
    blocked = values.get("blocked", 0)

    if total is None:
        total = available + blocked
    elif "available" not in values:
        available = max(total - blocked, 0)

    return PaybackPoints(total=total, available=available, blocked=blocked)


def _first_string(raw: dict[str, Any], keys: Iterable[str]) -> str:
    """Return the first non-empty string value for one of ``keys``."""
    for key in keys:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, list):
            joined = " ".join(str(item) for item in value if item)
            if joined.strip():
                return joined.strip()
    return ""


def parse_coupon(raw: dict[str, Any]) -> PaybackCoupon:
    """Convert one coupon JSON object into a :class:`PaybackCoupon`."""
    validity = raw.get("validity")
    if not isinstance(validity, dict):
        validity = {}

    status_label = _first_string(raw, ("statusLabel",))
    status = _first_string(raw, ("status", "couponStatusText")).lower()
    if not status and status_label:
        # The app API sometimes only ships a human readable status.
        normalized_label = status_label.strip().lower()
        if normalized_label.startswith("nicht") or "not activated" in normalized_label:
            status = "not_activated"
        elif "aktiviert" in normalized_label or "activated" in normalized_label:
            status = "activated"
    if not status:
        status = "activated" if raw.get("activated") or raw.get("isActivated") else "not_activated"

    buttons: list[CouponButton] = []
    raw_buttons = raw.get("buttonList")
    if isinstance(raw_buttons, list):
        for item in raw_buttons:
            if not isinstance(item, dict):
                continue
            buttons.append(
                CouponButton(
                    type=str(item.get("type") or ""),
                    label=item.get("label"),
                    action_url=item.get("action_url") or item.get("actionUrl"),
                )
            )

    coupon_id = str(
        raw.get("couponId") or raw.get("displayId") or raw.get("id") or ""
    )
    coupon_key = str(raw.get("id") or coupon_id)

    return PaybackCoupon(
        id=coupon_key,
        coupon_id=coupon_id,
        label=_first_string(raw, ("label", "headline", "title")),
        description=_first_string(raw, ("description", "shortDescription", "fullDescription")),
        partner=_first_string(raw, ("partnerDisplayName", "partnerName")),
        partner_short_name=_first_string(raw, ("partnerShortName", "partnerId")),
        status=status,
        coupon_type=_first_string(raw, ("couponType",)),
        status_label=status_label,
        valid_from=validity.get("validFrom") or raw.get("validFrom"),
        valid_to=validity.get("validTo") or raw.get("validTo"),
        buttons=buttons,
    )


_MOBILE_POINT_KEYS = (
    ("totalPoints", "availablePoints", "pendingPoints"),
    ("pointsTotal", "pointsAvailable", "pointsPending"),
    ("total", "available", "pending"),
)
_COUPON_MARKERS = (
    "label",
    "title",
    "headline",
    "statusLabel",
    "partnerDisplayName",
    "partnerName",
    "multiplier",
    "activated",
    "isActivated",
    "couponType",
)


def _find_mobile_points(node: Any) -> PaybackPoints | None:
    """Locate the points block inside an app API payload."""
    if isinstance(node, dict):
        for total_key, available_key, pending_key in _MOBILE_POINT_KEYS:
            if total_key in node or available_key in node or pending_key in node:
                total = _parse_int(node[total_key]) if total_key in node else None
                available = (
                    _parse_int(node[available_key]) if available_key in node else None
                )
                blocked = _parse_int(node[pending_key]) if pending_key in node else 0

                if total is None:
                    total = (available or 0) + blocked
                if available is None:
                    available = max(total - blocked, 0)

                return PaybackPoints(
                    total=total, available=available, blocked=blocked
                )

        for value in node.values():
            found = _find_mobile_points(value)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_mobile_points(item)
            if found is not None:
                return found
    return None


def _find_mobile_coupons(node: Any) -> list[PaybackCoupon]:
    """Collect coupon objects from an app API payload."""
    raw_coupons: list[dict[str, Any]] = []

    def visit(item: Any) -> None:
        if isinstance(item, dict):
            coupon_id = item.get("couponId") or item.get("id")
            if coupon_id and any(marker in item for marker in _COUPON_MARKERS):
                raw_coupons.append(item)
                return
            for value in item.values():
                visit(value)
        elif isinstance(item, list):
            for entry in item:
                visit(entry)

    visit(node)

    coupons: list[PaybackCoupon] = []
    seen: set[str] = set()
    for raw in raw_coupons:
        coupon = parse_coupon(raw)
        if not coupon.id or coupon.id in seen:
            continue
        seen.add(coupon.id)
        coupons.append(coupon)
    return coupons


def _find_mobile_string(node: Any, keys: Iterable[str]) -> str:
    """Find the first non-empty value for one of ``keys`` anywhere in ``node``."""
    if isinstance(node, dict):
        value = _first_string(node, keys)
        if value:
            return value
        for item in node.values():
            found = _find_mobile_string(item, keys)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_mobile_string(item, keys)
            if found:
                return found
    return ""


def parse_mobile_account(payload: dict[str, Any]) -> PaybackAccount:
    """Convert an app API account payload into a :class:`PaybackAccount`."""
    points = _find_mobile_points(payload)
    if points is None:
        raise PaybackApiError(
            "Could not find any points in the PAYBACK account payload"
        )

    customer_name = _find_mobile_string(payload, ("customerName", "displayName"))
    if not customer_name:
        first = _find_mobile_string(payload, ("firstName",))
        last = _find_mobile_string(payload, ("lastName",))
        customer_name = " ".join(part for part in (first, last) if part)

    return PaybackAccount(
        points=points,
        coupons=_find_mobile_coupons(payload.get("coupons") or payload),
        card_number=_find_mobile_string(
            payload, ("cardNumber", "cardNo", "loyaltyCardNumber")
        )
        or None,
        customer_name=customer_name or None,
    )


def _parse_meta(html: str, name: str) -> str | None:
    """Read a ``<meta name=... content=...>`` value."""
    pattern = re.compile(
        rf'<meta[^>]+name=["\']{re.escape(name)}["\'][^>]*>', re.IGNORECASE
    )
    for match in pattern.finditer(html):
        content = re.search(r'content=["\']([^"\']*)["\']', match.group(0), re.IGNORECASE)
        if content:
            return html_helper.unescape(content.group(1)).strip()
    return None


def _is_waf_response(status: int, body: str) -> bool:
    """Return True when Imperva/Incapsula served a challenge."""
    if status in (403, 429) and "_Incapsula_Resource" in body:
        return True
    lowered = body.lower()
    return (
        "_incapsula_resource" in lowered
        or "incapsula incident id" in lowered
        or "request unsuccessful. incapsula" in lowered
    )


def _is_login_response(url: str, body: str) -> bool:
    """Return True when the session is not logged in anymore."""
    if "/login" in url.lower() or "sso/login" in url.lower():
        return True
    lowered = body.lower()
    return 'name="password"' in lowered and "punktekonto" not in lowered


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class PaybackClient:
    """Synchronous client for the PAYBACK web endpoints."""

    def __init__(
        self,
        session_cookie: str | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        self._cookies = normalize_cookie_header(session_cookie)
        self._username = username or None
        self._password = password or None
        self._session: Any = None
        self._csrf: str | None = None
        self._rcid: str | None = None
        self._token: str | None = None
        self._mobile_failed = False
        if not self._cookies and not self.has_credentials:
            raise PaybackAuthError(
                "Configure a PAYBACK session cookie or e-mail/customer number "
                "and password"
            )

    @property
    def has_credentials(self) -> bool:
        """True when a user name and password are configured."""
        return bool(self._username and self._password)

    @property
    def uses_mobile_api(self) -> bool:
        """True when the app API is used instead of the session cookie."""
        return self.has_credentials and not self._mobile_failed

    # -- transport ---------------------------------------------------------

    def _get_session(self) -> Any:
        if self._session is not None:
            return self._session
        try:
            from curl_cffi import requests as curl_requests
        except ImportError as err:  # pragma: no cover - dependency is declared
            raise PaybackError("curl_cffi is not installed") from err

        session = curl_requests.Session()
        session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
                "Accept-Encoding": "gzip, deflate, br",
            }
        )
        self._session = session
        return session

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        session = self._get_session()
        headers: dict[str, str] = {}
        if self._cookies:
            headers["Cookie"] = format_cookie_header(self._cookies)
        headers.update(kwargs.pop("headers", {}))
        url = path if path.startswith("http") else f"{BASE_URL}{path}"
        try:
            response = session.request(
                method,
                url,
                headers=headers,
                impersonate="chrome",
                timeout=REQUEST_TIMEOUT,
                allow_redirects=True,
                **kwargs,
            )
        except Exception as err:  # curl_cffi raises its own error types
            raise PaybackError(f"Request to {path} failed: {err}") from err

        self._store_cookies(response)
        return response

    def _store_cookies(self, response: Any) -> None:
        """Keep cookies that PAYBACK refreshes during a request."""
        cookies = getattr(response, "cookies", None)
        if cookies is None:
            return

        items: Any
        try:
            items = cookies.get_dict().items()
        except Exception:  # noqa: BLE001 - different curl_cffi versions
            try:
                items = cookies.items()
            except Exception:  # noqa: BLE001
                return

        try:
            for name, value in items:
                if name and value is not None:
                    self._cookies[str(name)] = str(value)
        except (TypeError, ValueError):
            return

    def _check(self, response: Any, path: str) -> str:
        body = getattr(response, "text", "") or ""
        url = str(getattr(response, "url", f"{BASE_URL}{path}"))
        status = int(getattr(response, "status_code", 0))

        if _is_waf_response(status, body):
            raise PaybackWafError(
                "PAYBACK blocked the request with an Imperva challenge"
            )
        if _is_login_response(url, body):
            raise PaybackAuthError(
                "The PAYBACK session cookie is expired or not logged in"
            )
        if status in (401, 403):
            raise PaybackAuthError(f"PAYBACK returned HTTP {status}")
        if status >= 400:
            raise PaybackApiError(f"PAYBACK returned HTTP {status} for {path}")
        return body

    def _get(self, path: str) -> str:
        response = self._request(
            "GET",
            path,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            },
        )
        return self._check(response, path)

    def _bootstrap(self) -> None:
        """Read the CSRF token required for the coupon API."""
        page = self._get(COUPONS_PATH)
        csrf = _parse_meta(page, "csrf_token")
        rcid = _parse_meta(page, "rcid")
        if not csrf:
            raise PaybackApiError("Could not find the CSRF token on the coupon page")
        self._csrf = csrf
        self._rcid = rcid

    def _post_api(self, path: str, payload: dict[str, Any]) -> Any:
        """POST JSON to a coupon API route, refreshing the CSRF token if needed."""
        for attempt in (1, 2):
            if not self._csrf or attempt == 2:
                self._bootstrap()

            headers = {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Origin": BASE_URL,
                "Referer": f"{BASE_URL}{COUPONS_PATH}",
                "X-Xsrf-Token": self._csrf or "",
            }
            if self._rcid:
                headers["X-Page-Load-Rcid"] = self._rcid

            response = self._request("POST", path, json=payload, headers=headers)
            if response.status_code == 403 and attempt == 1:
                self._csrf = None
                continue

            body = self._check(response, path)
            if not body.strip():
                return {}
            try:
                return json.loads(body)
            except ValueError as err:
                raise PaybackApiError(f"Invalid JSON from {path}") from err

        raise PaybackApiError(f"Could not authenticate against {path}")

    # -- mobile app API ----------------------------------------------------

    def _mobile_login(self) -> None:
        """Log in to the app API and keep the bearer token."""
        if not self.has_credentials:
            raise PaybackAuthError("No PAYBACK credentials are configured")

        response = self._request(
            "POST",
            MOBILE_LOGIN_PATH,
            json={"principal": self._username, "password": self._password},
            headers=_mobile_headers(),
        )
        body = self._check(response, MOBILE_LOGIN_PATH)

        token: Any = None
        if body.strip():
            try:
                payload = json.loads(body)
            except ValueError as err:
                raise PaybackApiError("Invalid JSON from the PAYBACK login") from err
            if isinstance(payload, dict):
                token = payload.get("token") or payload.get("accessToken")

        if not token:
            raise PaybackAuthError(
                "The PAYBACK app login returned no session token; use a browser "
                "session cookie instead"
            )

        self._token = str(token)
        _LOGGER.debug("Authenticated against the PAYBACK app API")

    def _mobile_json(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> Any:
        """Call an app API route, logging in again once on a 401."""
        for attempt in (1, 2):
            if not self._token:
                self._mobile_login()

            headers = _mobile_headers()
            headers["Authorization"] = f"Bearer {self._token}"
            response = self._request(method, path, json=payload, headers=headers)

            if response.status_code == 401 and attempt == 1:
                self._token = None
                continue

            body = self._check(response, path)
            if not body.strip():
                return {}
            try:
                return json.loads(body)
            except ValueError as err:
                raise PaybackApiError(
                    f"Invalid JSON from the PAYBACK app API ({path})"
                ) from err

        raise PaybackApiError(
            f"Could not authenticate against the PAYBACK app API ({path})"
        )

    def _fetch_mobile_account(self) -> PaybackAccount:
        """Fetch points and coupons from the app API."""
        payload = self._mobile_json("GET", MOBILE_ACCOUNT_PATH)
        if not isinstance(payload, dict):
            raise PaybackApiError("Unexpected PAYBACK account payload")
        return parse_mobile_account(payload)

    # -- public API --------------------------------------------------------

    def fetch_points(self) -> tuple[PaybackPoints, str | None, str | None]:
        """Fetch the points page and return points, card number and name."""
        page = self._get(POINTS_PATH)
        points = parse_points(page)

        card_number = None
        for pattern in (
            r'"cardNumber"\s*:\s*"([^"]+)"',
            r'"kundennummer"\s*:\s*"([^"]+)"',
        ):
            match = re.search(pattern, page, re.IGNORECASE)
            if match:
                card_number = match.group(1).strip()
                break

        customer_name = None
        match = re.search(r'"customerName"\s*:\s*"([^"]+)"', page)
        if match:
            customer_name = match.group(1).strip()
        else:
            first = re.search(r'"firstName"\s*:\s*"([^"]+)"', page)
            last = re.search(r'"lastName"\s*:\s*"([^"]+)"', page)
            if first:
                customer_name = " ".join(
                    part for part in (first.group(1), last.group(1) if last else "") if part
                )

        return points, card_number, customer_name

    def fetch_coupons(self) -> list[PaybackCoupon]:
        """Fetch all available eCoupons."""
        data = self._post_api(COUPON_LIST_PATH, {})
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = (
                data.get("coupons")
                or data.get("couponList")
                or data.get("items")
                or []
            )
        else:
            items = []

        coupons: list[PaybackCoupon] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            coupon = parse_coupon(item)
            if not coupon.id or coupon.id in seen:
                continue
            seen.add(coupon.id)
            coupons.append(coupon)
        return coupons

    def fetch_account(self) -> PaybackAccount:
        """Fetch points and coupons in one go."""
        if self.uses_mobile_api:
            try:
                return self._fetch_mobile_account()
            except PaybackError as err:
                if not self._cookies:
                    raise
                _LOGGER.warning(
                    "The PAYBACK app API failed (%s); falling back to the "
                    "browser session cookie",
                    err,
                )
                self._mobile_failed = True

        points, card_number, customer_name = self.fetch_points()
        coupons = self.fetch_coupons()
        return PaybackAccount(
            points=points,
            coupons=coupons,
            card_number=card_number,
            customer_name=customer_name,
        )

    def activate_coupon(self, coupon_id: str) -> None:
        """Activate a single coupon by its coupon id."""
        if self.uses_mobile_api:
            self._mobile_json(
                "POST", MOBILE_ACTIVATE_PATH.format(coupon_id=coupon_id)
            )
            return

        self._post_api(COUPON_ACTIVATE_PATH, {"couponId": coupon_id})

    def activate_coupons(
        self,
        coupons: Iterable[PaybackCoupon],
        delay: float = DEFAULT_ACTIVATION_DELAY,
    ) -> tuple[list[str], list[str]]:
        """Activate several coupons and return (activated ids, failed ids)."""
        activated: list[str] = []
        failed: list[str] = []

        for coupon in coupons:
            try:
                self.activate_coupon(coupon.coupon_id or coupon.id)
            except (PaybackAuthError, PaybackWafError):
                raise
            except PaybackError as err:
                _LOGGER.warning("Could not activate coupon %s: %s", coupon.name, err)
                failed.append(coupon.id)
            else:
                _LOGGER.debug("Activated coupon %s", coupon.name)
                activated.append(coupon.id)
            time.sleep(delay)

        return activated, failed

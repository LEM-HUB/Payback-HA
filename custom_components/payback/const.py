"""Constants for the PAYBACK integration."""

DOMAIN = "payback"

CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_SESSION_COOKIE = "session_cookie"
CONF_UPDATE_INTERVAL = "update_interval"
CONF_AUTO_ACTIVATE = "auto_activate"

DEFAULT_UPDATE_INTERVAL = 60
MIN_UPDATE_INTERVAL = 15
MAX_UPDATE_INTERVAL = 1440

DEFAULT_ACTIVATION_DELAY = 1.5

PLATFORMS = ["sensor", "button"]

SERVICE_ACTIVATE_ALL = "activate_all_coupons"

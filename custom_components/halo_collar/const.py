DOMAIN = "halo_collar"

CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_EXPIRES_AT = "expires_at"
CONF_CLIENT_ID = "client_id"
CONF_CLIENT_SECRET = "client_secret"
# Entries without CONF_AUTH_METHOD use the password grant.
CONF_AUTH_METHOD = "auth_method"
AUTH_METHOD_SSO_PKCE = "sso_pkce"
CONF_SSO_ISSUER = "sso_issuer"
CONF_SSO_SUBJECT = "sso_subject"
CONF_CALLBACK_URL = "callback_url"

# Public OAuth client details extracted from the official Halo mobile app.
# These are static, app-level (not user) credentials shared by every install and
# are required by the Halo IdentityServer to exchange user credentials for tokens.
DEFAULT_CLIENT_ID = "halo.app.android"
DEFAULT_CLIENT_SECRET = "34fcPOX6rChDi83@"
DEFAULT_API_BASE = "https://api.halocollar.com"
DEFAULT_AUTH_BASE = "https://auth.halocollar.com"
DEFAULT_TOKEN_SCOPE = "openid email offline_access api.dogpark"

CONF_SCAN_INTERVAL = "scan_interval"
DEFAULT_SCAN_INTERVAL_SECONDS = 300
MIN_SCAN_INTERVAL_SECONDS = 60
MAX_SCAN_INTERVAL_SECONDS = 3600

CONF_ENABLE_FENCE_CONTROLS = "enable_fence_controls"
CONF_ALLOW_FENCE_DISABLE = "allow_fence_disable"
CONF_ENABLE_FIND_COLLAR = "enable_find_collar"
CONF_ENABLE_RECALL_WHISTLE = "enable_recall_whistle"
CONF_CONFIRM_RECALL_REGISTRATION = "confirm_recall_registration"
DEFAULT_ENABLE_FENCE_CONTROLS = False
DEFAULT_ALLOW_FENCE_DISABLE = False
DEFAULT_ENABLE_FIND_COLLAR = False
DEFAULT_ENABLE_RECALL_WHISTLE = False
CONF_ENABLE_FENCE_OUTLINES = "enable_fence_outlines"
DEFAULT_ENABLE_FENCE_OUTLINES = False
FIND_COLLAR_COOLDOWN_SECONDS = 60
RECALL_COOLDOWN_SECONDS = 60

# How long after the last collar report the connectivity sensor turns "offline".
CONF_STALE_AFTER = "stale_after"
DEFAULT_STALE_AFTER_SECONDS = 900
MIN_STALE_AFTER_SECONDS = 120
MAX_STALE_AFTER_SECONDS = 86400

PLATFORMS = ["sensor", "binary_sensor", "device_tracker", "event", "button", "switch"]

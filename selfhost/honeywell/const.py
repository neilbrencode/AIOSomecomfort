"""Support for Honeywell (US) Total Connect Comfort climate systems."""

DOMAIN = "honeywell"

CONF_COOL_AWAY_TEMPERATURE = "away_cool_temperature"
CONF_HEAT_AWAY_TEMPERATURE = "away_heat_temperature"
DEFAULT_COOL_AWAY_TEMPERATURE = 88
DEFAULT_HEAT_AWAY_TEMPERATURE = 61
RETRY = 3

# Self-hosted change (AIOSomecomfort fork issue #5): the portal often answers
# in 30-60 s, so requests get 60 s instead of the library's 30 s, and the
# climate entity polls every 90 s so a single-request poll that uses all of
# its timeout still finishes before the next one is due.
REQUEST_TIMEOUT = 60
POLL_INTERVAL = 90

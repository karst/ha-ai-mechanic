"""Constants for AI Mechanic."""

DOMAIN = "ai_mechanic"

CONF_BOT_TOKEN = "bot_token"
CONF_CHAT_ID = "chat_id"
CONF_KEY = "key"
CONF_SCAN_TIME = "scan_time"
CONF_DAILY = "daily_scan"
CONF_BATTERY = "battery_threshold"
CONF_AUTO_FIX = "auto_fix"

DEFAULT_SCAN_TIME = "10:00:00"
DEFAULT_BATTERY = 15

MAX_LINES = 5
OFFLINE_AFTER = 3600  # seconds before an offline device is a problem
URGENT_AFTER = 600  # same, for leak, smoke, gas and CO sensors
CLAUDE_SILENT_AFTER = 1800

SAFETY_CLASSES = {"moisture", "smoke", "gas", "carbon_monoxide"}
PROTECTED_DOMAINS = {"lock", "alarm_control_panel"}

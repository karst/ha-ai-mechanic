"""Constants for AI Mechanic."""

DOMAIN = "ai_mechanic"
VERSION = "0.25.0"

# Raise this when an update really needs a restart. See views.py.
SHELL_VERSION = 1

CONF_BOT_TOKEN = "bot_token"
CONF_CHAT_ID = "chat_id"
CONF_KEY = "key"
CONF_SCAN_TIME = "scan_time"
CONF_DAILY = "daily_scan"
CONF_BATTERY = "battery_threshold"
CONF_AUTO_FIX = "auto_fix"
CONF_AUTO_UPDATE = "auto_update"

DEFAULT_SCAN_TIME = "10:00:00"
DEFAULT_BATTERY = 15

MAX_LINES = 5
MAX_MESSAGES_PER_HOUR = 20  # from automations, against mistakes that repeat
OFFLINE_AFTER = 3600  # seconds before an offline device is a problem
URGENT_AFTER = 600  # same, for leak, smoke, gas and CO sensors
CLAUDE_SILENT_AFTER = 1800
OUT_OF_SYNC_AFTER = 7200

REPOSITORY = "karst/ha-ai-mechanic"
# GitHub moves this branch to a commit only after its tests pass.
TESTED_COMMIT_URL = f"https://api.github.com/repos/{REPOSITORY}/commits/stable"

SAFETY_CLASSES = {"moisture", "smoke", "gas", "carbon_monoxide"}
PROTECTED_DOMAINS = {"lock", "alarm_control_panel"}

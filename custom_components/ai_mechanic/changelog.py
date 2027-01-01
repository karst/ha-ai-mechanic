"""What changed, in words for the person who uses it. Newest first."""

from .const import VERSION

CHANGES: dict[str, list[str]] = {
    "0.31.0": [
        "Your daily update says which containers have a newer image, per project. You can "
        "also ask \"which containers can be updated?\"",
    ],
    "0.30.0": [
        "Say \"install all updates\": one tap on Allow, one backup, and one message at the end.",
        "An update or backup that hangs no longer blocks the rest. Ask \"how far are the "
        "updates?\" to see what is running.",
    ],
    "0.29.0": [
        "I can show which addresses are banned after wrong logins, and lift one ban "
        "after your tap on Allow. No restart needed.",
    ],
    "0.28.0": [
        "Say \"add this to Alexa and Google\" and I share a device with them, with the "
        "name you want to say. I can also list what they see, and remove it.",
    ],
    "0.27.0": [
        "I can ignore something only while a condition holds, such as lights that are "
        "offline because their wall switch is off.",
        "My Linux side no longer falls behind when you keep chatting.",
    ],
    "0.26.0": [
        "I can switch a plug, light or helper off and on to test an automation, after "
        "your tap on Allow. It always comes back on.",
    ],
    "0.25.0": [
        "Say \"update yourself\" and both my halves update right away, without waiting.",
    ],
    "0.24.0": [
        "Say \"start fresh\" and I begin a new chat right away, with my newest tools.",
        "After an update I get my new tools sooner: after 2 quiet minutes, not 10.",
    ],
    "0.23.0": [
        "I can make a new, empty dashboard when you ask, and put a card from "
        "Experiments on it.",
    ],
    "0.22.0": [
        "I can install a custom integration when you ask, after a backup and your tap "
        "on Allow. If it isn't in the Marketplace's own list, I check its code first.",
    ],
    "0.21.0": [
        "I can find out why Bluetooth doesn't work: the adapter, its driver and "
        "firmware, or the access that Home Assistant has.",
    ],
    "0.20.0": [
        "Your daily update says when Home Assistant finds a new device that it can "
        "add. I mention each one once, and remember which ones I listed before.",
    ],
    "0.19.0": [
        "I can list devices that Home Assistant has noticed but that you haven't "
        "added yet, with an integration that may fit.",
    ],
    "0.18.0": [
        "I can look back at what a sensor did in the last 10 days, "
        "and tell you if Home Assistant doesn't keep its history.",
    ],
    "0.17.1": [
        "Messages with text and pictures or lists together now reach me, and "
        "I say so when I can't read a message.",
    ],
    "0.17.0": [
        "I can read and search the notifications in Home Assistant, and dismiss "
        "them if you want. New ones are in the daily report.",
    ],
    "0.16.0": [
        "I remember what we were doing, also after a restart.",
        "After a long chat and an hour of quiet, I start fresh, which saves usage.",
    ],
    "0.15.0": [
        "I can change a few safe settings in your compose files, such as the "
        "version of an image. I can't see the rest of those files.",
    ],
    "0.14.0": [
        "I can start, stop and restart containers, and update a Compose project. "
        "I always ask first.",
    ],
    "0.13.0": [
        "I can check all your Docker containers, and see which ones aren't "
        "monitored yet. I never see their passwords or settings.",
    ],
    "0.12.0": [
        "You can tell me to update my Linux side, and I no longer call it old "
        "when it just hasn't reported yet.",
    ],
    "0.11.0": [
        "When I can't do something, I write a request that you can paste to Claude, "
        "so that it can give me the ability.",
    ],
    "0.10.1": ["The Linux update warns you if an old Claude window is still open."],
    "0.10.0": [
        "I can edit your YAML files and packages. I keep your comments and folders, "
        "and put a file back if Home Assistant finds a mistake in it.",
    ],
    "0.9.0": [
        "Home Assistant and my Linux side compare versions, "
        "and the one that is behind updates right away.",
    ],
    "0.8.0": [
        "I can look at your dashboards, match their style and improve an existing card.",
        "You can send me photos and screenshots.",
    ],
    "0.7.0": [
        "Ask me to tell you about something, such as a finished washing machine. "
        "I make an automation once, and Home Assistant sends the messages without AI.",
    ],
    "0.6.0": [
        "Ask me for a dashboard card. I put it in the Experiments dashboard, "
        "and publish it where you want once you like it.",
        "The daily report tells you what changed in me.",
    ],
    "0.5.0": ["I can update without restarting Home Assistant."],
    "0.4.0": [
        "I update myself after the tests pass.",
        "You can ask me to restart Home Assistant.",
    ],
    "0.3.0": ["I can use maintenance controls, such as Calibrate."],
    "0.2.0": [
        "You can tell me what to ignore.",
        "Scans are shorter, with related problems grouped.",
    ],
}


def changes_since(told: str | None) -> list[str]:
    """Return what is new since a version. Only the latest if that is unknown."""
    if told == VERSION:
        return []
    if told not in CHANGES:
        return CHANGES.get(VERSION, [])
    new = []
    for version, lines in CHANGES.items():
        if version == told:
            break
        new += lines
    return new

"""Remove credentials from text that is about to be logged or stored."""
import re

# Whoever has a webhook URL can post through it, so it is a credential. `requests`
# puts the full path in the message of every connection error.
_WEBHOOK_PATH = re.compile(r"/api/webhooks/[^\s'\"()]+")


def redact_webhook_urls(text: object) -> str:
    return _WEBHOOK_PATH.sub("/api/webhooks/<redacted>", str(text))

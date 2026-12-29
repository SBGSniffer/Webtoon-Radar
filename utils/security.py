import logging
import os
import traceback
from urllib.parse import quote


SECRET_ENVIRONMENT_KEYS = ("DISCORD_BOT_TOKEN", "IG_SESSIONID")


def redact_secrets(value):
    redacted = str(value)
    for key in SECRET_ENVIRONMENT_KEYS:
        secret = os.getenv(key, "")
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
            encoded_secret = quote(secret, safe="")
            if encoded_secret != secret:
                redacted = redacted.replace(encoded_secret, "[REDACTED]")
    return redacted


class SecretRedactionFilter(logging.Filter):
    def filter(self, record):
        record.msg = redact_secrets(record.getMessage())
        record.args = ()
        if record.exc_info:
            exception_text = "".join(
                traceback.format_exception(*record.exc_info)
            )
            record.exc_text = redact_secrets(exception_text)
            record.exc_info = None
        return True

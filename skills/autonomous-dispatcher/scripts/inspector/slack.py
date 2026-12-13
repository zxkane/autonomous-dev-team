"""Slack client (chat.postMessage only) and secret redaction."""
import json
import logging
import urllib.request
from typing import Callable

from . import guard

POST_URL = "https://slack.com/api/chat.postMessage"
POST_TIMEOUT = 30
TOKEN_TIMEOUT = 60

_SECRETS: "set[str]" = set()


class SlackError(Exception):
    """Message is a short code; it never carries a token or command output."""


def register_secret(value) -> None:
    if value:
        _SECRETS.add(value)


def registered_secrets() -> "tuple[str, ...]":
    """Every value register_secret was given (the Slack token, minted App tokens)."""
    return tuple(_SECRETS)


def redact(text: str) -> str:
    for secret in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


class Redactor(logging.Filter):
    """Masks registered secrets in the message, traceback and stack of a record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = None
        if record.exc_info:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
        elif record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


def read_token(runner, parameter: str, region: str) -> str:
    res = runner.run(["aws", "ssm", "get-parameter", "--name", parameter,
                      "--with-decryption", "--region", region,
                      "--query", "Parameter.Value", "--output", "text"],
                     timeout=TOKEN_TIMEOUT)
    token = res.stdout.strip() if res.returncode == 0 else ""
    if not token:
        raise SlackError("token_read_failed")
    register_secret(token)
    return token


def urllib_post(url: str, headers: dict, data: bytes, timeout: float) -> bytes:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec - fixed https URL
        return resp.read()


class Slack:
    def __init__(self, token: str, http_post: Callable = urllib_post):
        register_secret(token)
        self._token = token
        self._http_post = http_post

    def post(self, channel: str, text: str, thread_ts=None) -> str:
        """Post text with every token shape and registered secret masked: a
        message can carry text a model session wrote while it held a token."""
        body = {"channel": channel, "text": redact(guard.mask_tokens(text)),
                "unfurl_links": False, "unfurl_media": False}
        if thread_ts:
            body["thread_ts"] = thread_ts
        headers = {"Authorization": "Bearer " + self._token,
                   "Content-Type": "application/json; charset=utf-8"}
        try:
            raw = self._http_post(POST_URL, headers,
                                  json.dumps(body).encode("utf-8"), POST_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - only the class name is kept
            raise SlackError("http_error: %s" % type(exc).__name__) from None
        try:
            reply = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise SlackError("bad_response") from None
        if not isinstance(reply, dict):
            raise SlackError("bad_response")
        if not reply.get("ok"):
            raise SlackError(str(reply.get("error") or "unknown_error"))
        ts = reply.get("ts")
        if not ts:
            raise SlackError("bad_response")
        return str(ts)

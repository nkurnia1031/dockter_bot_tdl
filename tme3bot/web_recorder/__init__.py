"""Generic headless-browser Web Video Recorder add-on for tme3bot."""

from tme3bot.web_recorder.client import WebRecorderClient, WebRecorderClientError
from tme3bot.web_recorder.engine import (
    DEFAULT_PROXY_BYPASS,
    parse_cookies_for_url,
    redact_url_for_log,
    resolve_output_dir,
    sanitize_filename,
)

__all__ = [
    "DEFAULT_PROXY_BYPASS",
    "WebRecorderClient",
    "WebRecorderClientError",
    "parse_cookies_for_url",
    "redact_url_for_log",
    "resolve_output_dir",
    "sanitize_filename",
]

"""Slack control-panel integration and message references."""

import re

SLACK_TIMESTAMP = re.compile(r"[0-9]+\.[0-9]{6}")

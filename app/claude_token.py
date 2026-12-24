"""The optional long-lived Claude token (CLAUDE_CODE_OAUTH_TOKEN, from `claude setup-token`).

Kept out of `Settings` on purpose: that object is passed around and stored on `app.state`, so one
careless repr() would print the token. Only `build_scrubbed_env()` hands the value out, and only to
the `claude` agent; everything else here exists to keep it out of what agents print.
"""

import os
from typing import Optional

CLAUDE_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
TOKEN_MASK = "[REDACTED]"
# Every token starts with a public prefix (`sk-ant-oat01-`); a cut-off token longer than this is secret.
PUBLIC_PREFIX_CHARS = 16


def claude_oauth_token() -> Optional[str]:
    """The configured token, or None when the variable is unset or blank."""
    return os.environ.get(CLAUDE_TOKEN_ENV, "").strip() or None


def mask_token(text: str) -> str:
    """`text` with the token replaced. Unchanged when no token is configured."""
    token = claude_oauth_token()
    return text.replace(token, TOKEN_MASK) if token else text


class TokenMaskStream:
    """`mask_token` for text that arrives in pieces, where the token may be split between two.

    A tail that could be the start of the token is held back until the next piece decides, or until
    `flush()`. With no token configured nothing is ever held back.
    """

    def __init__(self) -> None:
        self._token = claude_oauth_token()
        self._held = ""

    def feed(self, text: str) -> str:
        if not self._token:
            return text
        text = (self._held + text).replace(self._token, TOKEN_MASK)
        keep = next(
            (n for n in range(min(len(self._token) - 1, len(text)), 0, -1) if text.endswith(self._token[:n])), 0
        )
        self._held = text[len(text) - keep:]
        return text[: len(text) - keep]

    def flush(self) -> str:
        """The held-back tail, now that nothing follows it. Masked if it is a token cut off midway."""
        held, self._held = self._held, ""
        return TOKEN_MASK if len(held) > PUBLIC_PREFIX_CHARS else held

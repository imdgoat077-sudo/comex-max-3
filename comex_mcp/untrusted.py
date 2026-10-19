"""
Untrusted-content framing.

Any text that originates from a web page (accessibility names, page text, element
values) is untrusted data and must never be presented to a model as instructions
(axis 1, findings 47/80/115). It is returned inside a nonce-tagged block so a
hostile page cannot forge the closing marker: the nonce is generated server-side
per response and is not present in the page.
"""

from __future__ import annotations

import secrets

OPEN_TEMPLATE = "[UNTRUSTED {label} START {nonce}]"
CLOSE_TEMPLATE = "[UNTRUSTED {label} END {nonce}]"


def new_nonce() -> str:
    return secrets.token_hex(8)


def fence(text: str, *, label: str = "PAGE", nonce: str | None = None) -> str:
    """Wrap page-derived text in nonce-tagged untrusted delimiters."""
    nonce = nonce or new_nonce()
    return f"{OPEN_TEMPLATE.format(label=label, nonce=nonce)}\n{text}\n{CLOSE_TEMPLATE.format(label=label, nonce=nonce)}"


def marker_pair(*, label: str = "PAGE") -> tuple[str, str]:
    """Convenience for callers that need the exact open/close strings."""
    nonce = new_nonce()
    return OPEN_TEMPLATE.format(label=label, nonce=nonce), CLOSE_TEMPLATE.format(label=label, nonce=nonce)

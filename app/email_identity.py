"""Email identifiers shared by registration, authentication and lockout."""

import re
from unicodedata import normalize

_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def has_ascii_controls(text: str) -> bool:
    return any(ord(character) < 32 or ord(character) == 127 for character in text)


def email_identity(email: str) -> str | None:
    value = email.strip()
    if len(value) > 254 or has_ascii_controls(email) or not _EMAIL.fullmatch(value):
        return None
    local, domain = value.rsplit("@", maxsplit=1)
    domain = normalize("NFC", domain.lower())
    try:
        ascii_domain = domain.encode("idna")
        # Avoid mapping a browser-distinct Unicode domain onto a different host.
        if not domain.isascii() and ascii_domain.decode("idna") != domain:
            return None
    except UnicodeError:
        return None
    canonical = f"{normalize('NFC', local.casefold())}@{ascii_domain.decode('ascii')}"
    return canonical if len(canonical) <= 254 else None

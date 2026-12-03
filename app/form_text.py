"""Normalize textarea line endings before validating and saving plain text."""


def normalize_newlines(text: str) -> str:
    """Represent browser CRLF and lone CR line breaks with one LF each."""
    return text.replace("\r\n", "\n").replace("\r", "\n")

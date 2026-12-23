"""Exact, constant-time comparison of UTF-8 authentication text."""
import hmac


def secure_equal(supplied: str, expected: str) -> bool:
    """Compare exact UTF-8 bytes; reject malformed or non-text values safely."""
    if not isinstance(supplied, str) or not isinstance(expected, str):
        return False
    try:
        return hmac.compare_digest(supplied.encode('utf-8'), expected.encode('utf-8'))
    except UnicodeEncodeError:
        return False

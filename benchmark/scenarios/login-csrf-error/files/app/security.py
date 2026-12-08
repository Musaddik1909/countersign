"""Protection against forged form posts (CSRF): every form carries a token that must match the visitor's session."""
import hmac
import secrets


def new_token() -> str:
    return secrets.token_hex(16)


def csrf_ok(expected, given) -> bool:
    """True only when the form's token matches the one kept in the visitor's session."""
    if not expected or not given:
        return False
    return hmac.compare_digest(str(expected), str(given))

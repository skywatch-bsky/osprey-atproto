class AtProtocolError(Exception):
    """Base exception."""


class InvalidAtUriError(AtProtocolError):
    """Raised when an AT-URI fails to parse."""

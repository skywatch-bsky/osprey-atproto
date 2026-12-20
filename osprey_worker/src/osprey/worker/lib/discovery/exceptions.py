class ServiceException(Exception):
    """Base class for all discovery exceptions."""


class ServiceUnavailable(ServiceException):
    """Raised when there are no instances available for service."""

"""Exceptions used by pytboss."""


class Error(Exception):
    """Base exception class."""


class RPCError(Error):
    """Raised when an RPC returns an error.

    :param message: The error message returned by the device.
    :param code: The error code returned by the device, if it sent one.
    """

    def __init__(self, message: str = "", code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class InvalidGrill(Error):
    """Raised when an unknown or unsupported grill is requested."""


class GrillUnavailable(Error):
    """Raised when a grill is unavailable."""


class NotConnectedError(Error):
    """Raised when there is no open connection."""


class Unauthorized(RPCError):
    """Raised when a request is not authorized.

    This is a subclass of `RPCError`, so code that catches `RPCError` also
    catches this. `pytboss.auth` also raises it when the cloud refuses the
    account credentials. That is not an RPC. For this reason, you can also
    create it with only a message, as with `Error`.
    """


class UnsupportedOperation(Error):
    """Raised when the grill does not support an operation."""

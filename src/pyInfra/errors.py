"""Small exception hierarchy for pyInfra."""


class InfraError(Exception):
    """Base class for pyInfra errors."""


class ConfigurationError(InfraError):
    """Raised when configuration is invalid."""


class SerializationError(InfraError):
    """Raised when a value cannot be serialized or deserialized."""


class PersistenceError(InfraError):
    """Raised when SQLite persistence fails."""


class ClosedInfraError(InfraError):
    """Raised when code uses an Infra instance after it is closed."""


class IdempotencyConflict(InfraError):
    """Raised when an idempotency key is reused incorrectly."""


class BackpressureError(InfraError):
    """Raised when a configured safety limit would be exceeded."""


# Alias used in some places
PyInfraError = InfraError


class CircuitOpenError(InfraError):
    """Raised when a circuit breaker is in the OPEN state."""


class RateLimitExceeded(InfraError):
    """Raised by the ``@infra.rate_limit`` decorator when a limit is exceeded."""


class CryptoUnavailableError(InfraError):
    """Raised when encryption is requested but ``cryptography`` is not installed."""


class DecryptionError(InfraError):
    """Raised when an envelope cannot be decrypted (tamper, wrong key, bad format)."""

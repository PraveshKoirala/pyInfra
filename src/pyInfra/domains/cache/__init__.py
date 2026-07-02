"""Cache domain public exports."""

from .api import CacheDomain
from .records import CacheEntry

__all__ = ["CacheDomain", "CacheEntry"]

"""Feed parsing and validation (pure: no database, no network)."""

from catalog_sync.feed.parser import parse_feed
from catalog_sync.feed.result import (
    FeedRow,
    FeedWarning,
    FieldError,
    FileIssue,
    ParsedFeed,
    RowError,
    RowErrorCode,
    WarningCode,
)

__all__ = [
    "FeedRow",
    "FeedWarning",
    "FieldError",
    "FileIssue",
    "ParsedFeed",
    "RowError",
    "RowErrorCode",
    "WarningCode",
    "parse_feed",
]

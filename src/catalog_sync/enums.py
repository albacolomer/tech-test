"""Vocabulary shared by the database and the business logic.

Kept free of SQLAlchemy so pure modules (feed parser, sync planner) can use it.
Stored as text with a CHECK constraint, so adding a value is a plain migration.
"""

from enum import StrEnum


class ImportStatus(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"  # a file-level guard tripped; catalog unchanged
    FAILED = "failed"  # the transaction failed (database error, bug); catalog unchanged


class RejectionReason(StrEnum):
    """Why a whole feed was rejected (file-level guards)."""

    UNDECODABLE = "undecodable"  # not valid UTF-8 / not CSV
    HEADER_MISMATCH = "header_mismatch"
    NO_ROWS = "no_rows"
    TRUNCATED = "truncated"  # no final newline, or malformed last row
    TOO_MANY_REMOVED = "too_many_removed"  # would deactivate > X% of active products
    TOO_MANY_INVALID = "too_many_invalid"  # > Y% of data rows invalid


class ProductEventKind(StrEnum):
    CREATED = "created"
    UPDATED = "updated"
    REMOVED = "removed"  # no longer in the feed
    RESTORED = "restored"  # back in the feed after a removal


class SyncRunStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    # Finished, but something needs attention: failed operations, blocked
    # deletions or unavailable accounts.
    PARTIAL = "partial"
    FAILED = "failed"  # stopped before executing (e.g. no accepted catalog)
    INTERRUPTED = "interrupted"  # the process died; found by the next run


class OperationAction(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


class OperationReason(StrEnum):
    MISSING = "missing"  # create: wanted in the account, not published
    OUTDATED = "outdated"  # update: title or price differ
    NOT_IN_CATALOG = "not_in_catalog"  # delete: product removed or unknown sku
    ACCOUNT_NOT_REQUESTED = "account_not_requested"  # delete: account not in store_id
    DUPLICATE = "duplicate"  # delete: extra listing for the same sku and account


class OperationStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    # The write may or may not have been applied (504 / timeout). Final for this run:
    # the next sync re-reads the account and decides.
    UNCERTAIN = "uncertain"
    BLOCKED = "blocked"  # delete held back by the per-account deletion cap
    SKIPPED = "skipped"  # not attempted: the account became unavailable
    INTERRUPTED = "interrupted"  # left unfinished by a run that died


class OperationOutcome(StrEnum):
    """How a succeeded operation succeeded."""

    APPLIED = "applied"
    RECOVERED = "recovered"  # POST response lost (504 / timeout); the listing was found
    ALREADY_DELETED = "already_deleted"  # DELETE answered 404: the listing was not there


class AlertKind(StrEnum):
    FEED_REJECTED = "feed_rejected"
    DELETES_BLOCKED = "deletes_blocked"
    ACCOUNT_UNAVAILABLE = "account_unavailable"  # token expired/invalid, account missing

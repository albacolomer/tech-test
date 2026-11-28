"""Process exit codes. Commands run unattended from cron, so the exit code is how
problems get noticed; each non-zero code means something specific."""

from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    # Unexpected error, invalid configuration, or a failed check.
    FAILURE = 1
    # Wrong command-line usage (Click's own code for usage errors).
    USAGE = 2
    # import: the whole feed was rejected by a file-level guard; catalog unchanged.
    FEED_REJECTED = 3
    # sync: finished, but some operations or accounts failed (retried next run).
    SYNC_INCOMPLETE = 4
    # sync: the deletion cap blocked the deletions of at least one account.
    DELETES_BLOCKED = 5

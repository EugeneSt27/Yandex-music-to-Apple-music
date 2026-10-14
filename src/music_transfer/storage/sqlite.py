"""TODO: SQLite repository for matches and import operation state.

Record operations before sending writes. An uncertain POST outcome requires
reconciliation against the destination, not a blind retry.
"""

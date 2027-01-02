"""Internal shared local transaction seam; not a runtime admission authority.

Only trusted noncommitting operations and read-only immutable snapshots
on the same connection may participate. Not protection from arbitrary SQL,
legacy writers, external tampering or hidden exceptions inside callbacks.
"""
from contextlib import contextmanager


class FinancialTransactionError(RuntimeError):
    """A provisional financial operation cannot be committed."""


class _FinancialWrite:
    def __init__(self, db, snapshots):
        self._db = db
        self._snapshots = dict(snapshots)
        self._poisoned = False
        self._applying = False
        self._closed = False
        if not self._snapshots:
            raise ValueError("FINANCIAL_COMPONENTS_REQUIRED")
        self._expected = {name: read() for name, read in self._snapshots.items()}

    def _require_active(self):
        if self._closed or self._poisoned or not self._db.in_transaction:
            raise FinancialTransactionError("FINANCIAL_TRANSACTION_UNUSABLE")

    def _verify(self, *, except_component=None):
        self._require_active()
        for name, read in self._snapshots.items():
            if name == except_component:
                continue
            try:
                actual = read()
            except Exception as exc:
                raise FinancialTransactionError(
                    "FINANCIAL_COMPONENT_WRITE_MISMATCH:" + name) from exc
            if actual != self._expected[name]:
                raise FinancialTransactionError("FINANCIAL_COMPONENT_WRITE_MISMATCH:" + name)

    def check(self, operation, *args, **kwargs):
        """Run a trusted read-only comparison without refreshing any snapshot.

        Reject net changes to any registered component and any counted DML,
        even if the callback restores the old rows. A caught failure still
        poisons the owner. This is not a sandbox for arbitrary SQL or DDL.
        """
        entered = False
        try:
            self._require_active()
            if self._applying:
                raise FinancialTransactionError("INVALID_FINANCIAL_OPERATION")
            self._applying = True
            entered = True
            self._verify()
            changes = self._db.total_changes
            result = operation(*args, **kwargs)
            self._verify()
            if self._db.total_changes != changes:
                raise FinancialTransactionError("FINANCIAL_READ_ONLY_WRITE")
            return result
        except BaseException:
            self._poisoned = True
            raise
        finally:
            if entered:
                self._applying = False

    def apply(self, component, operation, *args, **kwargs):
        """Run one component primitive; its locally checked result is provisional.

        Even if recovery catches an exception, the owner cannot commit.
        The named component must verify its own permitted write set.
        """
        try:
            self._require_active()
            if self._applying or component not in self._snapshots:
                raise FinancialTransactionError("INVALID_FINANCIAL_OPERATION")
            self._applying = True
            self._verify()
            result = operation(*args, **kwargs)
            self._verify(except_component=component)
            self._expected[component] = self._snapshots[component]()
            self._require_active()
            return result
        except BaseException:
            self._poisoned = True
            raise
        finally:
            self._applying = False


def _recover_failed_write(db, original):
    """Preserve the initiating error; discard connection on uncertain cleanup."""
    try:
        if db.in_transaction:
            db.execute("ROLLBACK")
    except BaseException as rollback:
        original.add_note(f"Financial rollback/state check failed: {rollback!r}")
        try:
            db.close()
        except BaseException as disposal:
            # Trusted caller must quarantine the entire owner; this
            # local seam is not a protected operation registry.
            original.add_note(f"Financial connection close failed: {disposal!r}")
            raise original from disposal


def _receipt_namespace_entries(db):
    """Reserve the complete namespace; SQL LIKE underscores are wildcards."""
    prefix = "financial_operation_receipts_"
    return tuple(db.execute(
        "SELECT name,tbl_name FROM main.sqlite_master WHERE "
        "substr(lower(name),1,?)=? OR substr(lower(tbl_name),1,?)=?",
        (len(prefix), prefix, len(prefix), prefix)))


def _reject_unsupported_receipt_store(db):
    # Preserve V1 behavior. Do not mistake V2/unknown catalogs for fixtures.
    if any(table != "financial_operation_receipts_v1"
           for name, table in _receipt_namespace_entries(db)):
        raise ValueError("FINANCIAL_RECEIPT_VERSION_UNSUPPORTED")


def _reject_receipt_store(db):
    """Reject the protected namespace, even if empty or malformed.

    Constructors also call this before persistent journal configuration.
    This observation is not enrollment evidence or a cross-connection lock;
    the writer must repeat it inside BEGIN IMMEDIATE.
    """
    if _receipt_namespace_entries(db):
        raise ValueError("PROTECTED_FINANCIAL_OWNER_REQUIRED")


@contextmanager
def _legacy_financial_write(db, *, reject_receipt_store=False):
    """Contain acknowledgements for standalone writers; not admission authority.

    Legacy callers remain outside protected financial continuity. Never retry
    an ambiguous commit here or roll back a pre-existing caller transaction.
    """
    if db.in_transaction:
        raise FinancialTransactionError("NESTED_FINANCIAL_TRANSACTION")
    try:
        db.execute("BEGIN IMMEDIATE")
        if reject_receipt_store:
            _reject_receipt_store(db)
        yield
        db.execute("COMMIT")
    except BaseException as original:
        _recover_failed_write(db, original)
        raise


@contextmanager
def _financial_write(db, snapshots, *, commit_fence=None):
    """Own BEGIN IMMEDIATE, final component checks and the sole commit.

    Callbacks must not issue transaction-control SQL or bypass apply.
    All snapshots must be read-only, immutable and use the same connection.
    No external I/O is permitted under the lock except the explicitly
    supplied restricted V3 registry eligibility check before callbacks and
    fence around the sole COMMIT.
    That fence is not a runtime authorization or recovery mechanism.
    """
    if commit_fence is not None:
        from ._financial_operation_registry import _StagedCommitFence
        from ._pinned_loss_incurred import _LossIncurredCommitFence
        if type(commit_fence) not in (_StagedCommitFence, _LossIncurredCommitFence):
            raise FinancialTransactionError("INVALID_FINANCIAL_COMMIT_FENCE")
    if db.in_transaction:
        raise FinancialTransactionError("NESTED_FINANCIAL_TRANSACTION")
    tx = None
    try:
        db.execute("BEGIN IMMEDIATE")
        _reject_unsupported_receipt_store(db)
        if commit_fence is not None:
            commit_fence._require_unconsumed(db)
        tx = _FinancialWrite(db, snapshots)
        yield tx
        tx._verify()
        if commit_fence is None:
            db.execute("COMMIT")
        else:
            with commit_fence.hold(db):
                # The locked final check immediately before submitting COMMIT
                # is the observation authorization linearization point, not
                # a claim that fsync/acknowledgement completes by the deadline.
                # A later error cannot retroactively roll back a durable commit.
                commit_fence._require_observation_fresh()
                db.execute("COMMIT")
    except BaseException as original:
        if tx is not None:
            tx._poisoned = True
        # BEGIN or COMMIT may execute before its acknowledgement raises.
        # An exception is not proof of no effect; require durable recovery.
        _recover_failed_write(db, original)
        raise
    finally:
        if tx is not None:
            tx._closed = True

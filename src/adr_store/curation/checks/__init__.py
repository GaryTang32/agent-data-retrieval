"""The audit's checks (Phase 6 spec §5): importing this package fills `CHECKS`, one function per
fault. A check reads an `AuditCtx` and returns its findings sorted by finding id; it writes
nothing."""

from adr_store.curation.checks import (  # noqa: F401  (fill CHECKS)
    conflicts,
    fields,
    golden,
    parts,
    references,
    validity,
)
from adr_store.curation.checks.common import (
    CHECKS,
    STEWARD_ONLY,
    AuditCtx,
    in_force,
    load_audit_ctx,
    reslice,
)

__all__ = ["CHECKS", "STEWARD_ONLY", "AuditCtx", "in_force", "load_audit_ctx", "reslice"]

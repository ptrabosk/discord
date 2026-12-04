"""Replace an agent's week in When I Work: create everything new first, then remove the old shifts.

If any creation fails, the new shifts are deleted again and the old ones are left alone.
Only ids from `existing` or created here are ever deleted.
"""
import logging
from dataclasses import dataclass, field

from scheduling.wiw import WiwShift

log = logging.getLogger(__name__)


@dataclass
class ApplyResult:
    ok: bool
    created: list[WiwShift]
    replaced: list[WiwShift]
    error: str = ""
    rolled_back: bool = False
    leftover_ids: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


async def apply_schedule(client, *, user_id: int, location_id: int, color: str, shifts: list[tuple[str, str]],
                         existing: list[WiwShift]) -> ApplyResult:
    created: list[WiwShift] = []
    try:
        for start, end in shifts:
            created.append(
                await client.create_shift(user_id=user_id, location_id=location_id, color=color, start=start, end=end)
            )
    except Exception as exc:
        log.exception("Creating shift failed; rolling back %d created", len(created))
        leftover = []
        for shift in created:
            try:
                await client.delete_shift(shift.id)
            except Exception:
                log.exception("Rollback delete of shift %s failed", shift.id)
                leftover.append(shift.id)
        return ApplyResult(False, created, [], error=str(exc) or type(exc).__name__,
                           rolled_back=not leftover, leftover_ids=leftover)

    replaced, warnings = [], []
    for old in existing:
        try:
            await client.delete_shift(old.id)
            replaced.append(old)
        except Exception as exc:
            log.exception("Deleting old shift %s failed", old.id)
            warnings.append(f"Old shift {old.id} ({old.start} - {old.end}) could not be removed: {exc}")
    return ApplyResult(True, created, replaced, warnings=warnings)

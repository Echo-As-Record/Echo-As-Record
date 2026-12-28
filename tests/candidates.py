"""事务测试用：将合成行（包括待复核的坏行）封存为与真实任务相同的候选序列。"""

from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from src.eupho_core.database import Database
from src.eupho_core.processing import outcomes
from src.eupho_core.processing.coverage import Coverage
from src.eupho_core.processing.live_tasks import Attempt, LiveRun
from src.eupho_core.processing.staging import Candidates
from src.tenon_rpc import Frame


def complete(
    db: Database,
    run: LiveRun,
    attempt: Attempt,
    rows: list[Frame] | Candidates,
    *,
    verified: bool,
    coverage: Coverage | None = None,
    current: Callable[[], bool],
) -> bool:
    if isinstance(rows, Candidates):
        return outcomes.complete(
            db,
            run,
            attempt,
            rows,
            verified=verified,
            current=current,
            coverage=coverage,
        )
    with TemporaryDirectory() as folder:
        candidates = Candidates(attempt.claim_id, Path(folder))
        try:
            for row in rows:
                candidates.append(row, lambda _: 0)
            candidates.seal()
            return outcomes.complete(
                db,
                run,
                attempt,
                candidates,
                verified=verified,
                current=current,
                coverage=coverage,
            )
        finally:
            candidates.close()

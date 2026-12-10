"""
run_scoring's claim step, exercised without a database or a model.

The case that matters: a Cloud Tasks retry of a job that was given up on,
arriving after a newer job for the same protein took the one live slot.
"""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy.exc import IntegrityError

import worker.scoring_job as scoring_job


class _Session:
    def __init__(self) -> None:
        self.rolled_back = False

    async def rollback(self) -> None:
        self.rolled_back = True


class _ScorerThatMustNotRun:
    def per_position_log_probs(self, sequence: str):  # noqa: ANN201
        raise AssertionError("a superseded job must never reach the model")


async def test_a_superseded_retry_stands_down_without_scoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: dict[str, str] = {}

    class _JobService:
        def __init__(self, session: _Session) -> None:
            self.session = session

        async def mark_running(self, job_id: str) -> None:
            raise IntegrityError("UPDATE jobs", {}, Exception("duplicate key"))

        async def mark_error(self, job_id: str, error_message: str) -> None:
            assert self.session.rolled_back, "must roll back before writing again"
            errors[job_id] = error_message

    @asynccontextmanager
    async def _factory():  # noqa: ANN202
        yield _Session()

    monkeypatch.setattr(scoring_job, "JobService", _JobService)
    monkeypatch.setattr(scoring_job, "async_session_factory", _factory)

    # Must return normally: raising would make Cloud Tasks retry it twice more.
    out = await scoring_job.run_scoring(
        _ScorerThatMustNotRun(),  # type: ignore[arg-type]
        job_id="old-retry",
        sequence_hash="a" * 64,
        model_id="esm2_t33_650M_UR50D",
    )

    assert out["superseded"] is True
    assert errors == {"old-retry": scoring_job.SUPERSEDED}

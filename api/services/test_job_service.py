"""
Input-validation tests for JobService.

These cover the two ways a malformed job request used to get through, both
of which cost real money rather than merely returning an ugly response.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.job_service import (
    DailyLimitReached,
    JobService,
    UnknownProtein,
    UnsupportedModel,
)
from api.services.uniprot_client import _echo_safe
from config import get_settings
from contracts.schemas import JobStatus
from db.models import Job


def as_session(fake: Any) -> AsyncSession:
    """The fakes below implement only the handful of methods these paths use."""
    return cast(AsyncSession, fake)


class _NeverCalledSession:
    """Fails loudly if validation lets anything reach the database."""

    async def execute(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("validation should have rejected this first")


class _NoProteinSession:
    """A session whose protein lookup always comes back empty."""

    def __init__(self) -> None:
        self.added: list = []

    async def execute(self, *args, **kwargs):  # noqa: ANN002, ANN003
        class _Result:
            @staticmethod
            def scalar_one_or_none():
                return None

        return _Result()

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        pass


class _RecordingDispatcher:
    def __init__(self) -> None:
        self.calls: list = []

    async def dispatch(self, **kwargs) -> None:  # noqa: ANN003
        self.calls.append(kwargs)


async def test_unknown_model_is_rejected_before_any_db_work() -> None:
    """
    An unrecognised model can never match a cached matrix, so it used to
    create a job and wake the worker for a full scoring run every single
    time, then store the result under a model that doesn't exist.
    """
    service = JobService(
        session=as_session(_NeverCalledSession()),
        dispatcher=_RecordingDispatcher(),
    )
    with pytest.raises(UnsupportedModel, match="Unknown model"):
        await service.create_or_reuse(sequence_hash="a" * 64, model_id="not-a-model")


async def test_unknown_protein_is_rejected_and_nothing_is_dispatched() -> None:
    """Previously a foreign-key violation surfacing as a 500."""
    dispatcher = _RecordingDispatcher()
    service = JobService(session=as_session(_NoProteinSession()), dispatcher=dispatcher)
    with pytest.raises(UnknownProtein, match="Resolve the protein first"):
        await service.create_or_reuse(
            sequence_hash="0" * 64, model_id="esm2_t33_650M_UR50D"
        )
    assert dispatcher.calls == []


class _ScriptedSession:
    """
    Protein always exists; cache state, the 24h count and any in-flight jobs
    are configurable.

    The three queries `create_or_reuse` makes, in order: the protein row, the
    score matrix, then any job already queued or running for this protein.
    """

    def __init__(
        self, *, cached: bool, jobs_today: int, inflight: list | None = None
    ) -> None:
        self.cached = cached
        self.jobs_today = jobs_today
        self.inflight = inflight or []
        self.added: list = []
        self._executes = 0

    async def execute(self, *args, **kwargs):  # noqa: ANN002, ANN003
        self._executes += 1
        stage = self._executes
        cached = self.cached
        inflight = self.inflight

        class _Result:
            @staticmethod
            def scalar_one_or_none():
                if stage == 1:
                    return "a" * 64  # the protein row exists
                return object() if cached else None  # the score matrix

            @staticmethod
            def scalars():
                return iter(inflight)

        return _Result()

    async def scalar(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return self.jobs_today

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        pass


def _with_limit(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    model_id = get_settings().default_model_id
    monkeypatch.setattr(
        "api.services.job_service.get_settings",
        lambda: SimpleNamespace(
            default_model_id=model_id, max_new_jobs_per_day=limit
        ),
    )


async def test_new_scoring_is_refused_once_the_daily_budget_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Scoring is the only expensive thing here and the API is public, so without
    a ceiling an unattended deployment has no upper bound on spend.
    """
    _with_limit(monkeypatch, 5)
    dispatcher = _RecordingDispatcher()
    service = JobService(
        session=as_session(_ScriptedSession(cached=False, jobs_today=5)),
        dispatcher=dispatcher,
    )
    with pytest.raises(DailyLimitReached, match="5 new proteins a day"):
        await service.create_or_reuse(
            sequence_hash="a" * 64, model_id=get_settings().default_model_id
        )
    # The point of the guard is that the worker is never woken.
    assert dispatcher.calls == []


async def test_cached_proteins_are_served_even_with_the_budget_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The guard must never touch the cache-hit path. A cache hit costs nothing,
    and refusing one would take the demo examples down precisely when someone
    is looking at them.
    """
    _with_limit(monkeypatch, 5)
    service = JobService(
        session=as_session(_ScriptedSession(cached=True, jobs_today=500)),
        dispatcher=_RecordingDispatcher(),
    )
    _job_id, status, cached = await service.create_or_reuse(
        sequence_hash="a" * 64, model_id=get_settings().default_model_id
    )
    assert cached is True
    assert status is JobStatus.DONE


async def test_budget_below_the_limit_dispatches_normally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _with_limit(monkeypatch, 5)
    dispatcher = _RecordingDispatcher()
    service = JobService(
        session=as_session(_ScriptedSession(cached=False, jobs_today=4)),
        dispatcher=dispatcher,
    )
    _job_id, status, cached = await service.create_or_reuse(
        sequence_hash="a" * 64, model_id=get_settings().default_model_id
    )
    assert (cached, status) == (False, JobStatus.QUEUED)
    assert len(dispatcher.calls) == 1


async def test_zero_is_the_emergency_brake_not_unlimited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Zero must mean "score nothing new", never "no ceiling".

    Anyone setting this in a hurry is trying to stop spending. If the
    intuitive value quietly removed the cap instead, the one lever meant to
    halt costs would be the lever that uncaps them.
    """
    _with_limit(monkeypatch, 0)
    dispatcher = _RecordingDispatcher()
    service = JobService(
        session=as_session(_ScriptedSession(cached=False, jobs_today=0)),
        dispatcher=dispatcher,
    )
    with pytest.raises(DailyLimitReached, match="aren't being scored"):
        await service.create_or_reuse(
            sequence_hash="a" * 64, model_id=get_settings().default_model_id
        )
    assert dispatcher.calls == []


async def test_zero_still_serves_everything_already_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The brake must stop spending without taking the site down."""
    _with_limit(monkeypatch, 0)
    service = JobService(
        session=as_session(_ScriptedSession(cached=True, jobs_today=0)),
        dispatcher=_RecordingDispatcher(),
    )
    _job_id, status, cached = await service.create_or_reuse(
        sequence_hash="a" * 64, model_id=get_settings().default_model_id
    )
    assert (cached, status) == (True, JobStatus.DONE)


async def test_a_negative_limit_disables_the_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Escape hatch for local development."""
    _with_limit(monkeypatch, -1)
    dispatcher = _RecordingDispatcher()
    service = JobService(
        session=as_session(_ScriptedSession(cached=False, jobs_today=10_000)),
        dispatcher=dispatcher,
    )
    await service.create_or_reuse(
        sequence_hash="a" * 64, model_id=get_settings().default_model_id
    )
    assert len(dispatcher.calls) == 1


def test_echo_safe_strips_control_characters_and_truncates() -> None:
    """Error strings go to the log as well as the client, so a newline in the
    input must not be able to forge a second log line."""
    assert "\n" not in _echo_safe("TP53\nP04637")
    assert _echo_safe("TP53\nP04637") == "TP53P04637"
    assert _echo_safe("\r\n\t") == ""
    long = _echo_safe("A" * 500)
    assert len(long) <= 61 and long.endswith("…")
    # Ordinary input is untouched.
    assert _echo_safe("TP53") == "TP53"


def _job(status: str, *, age_seconds: int, job_id: str = "live-job") -> Job:
    return Job(
        job_id=job_id,
        sequence_hash="a" * 64,
        model_id=get_settings().default_model_id,
        status=status,
        created_at=datetime.now(timezone.utc) - timedelta(seconds=age_seconds),
    )


async def test_a_protein_already_being_scored_is_joined_not_rescored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The duplicate-submission case. Scoring is deterministic, so a second run
    can only cost -- and in production three clicks on one 414-residue protein
    became two complete scoring runs plus an aborted dispatch.
    """
    _with_limit(monkeypatch, 15)
    session = _ScriptedSession(
        cached=False, jobs_today=0, inflight=[_job("running", age_seconds=120)]
    )
    dispatcher = _RecordingDispatcher()
    svc = JobService(session=as_session(session), dispatcher=dispatcher)

    job_id, status, cached = await svc.create_or_reuse(
        "a" * 64, get_settings().default_model_id
    )

    assert job_id == "live-job"
    assert status is JobStatus.RUNNING
    assert cached is False
    assert dispatcher.calls == [], "must not enqueue a second run"
    assert session.added == [], "must not write a second job row"


async def test_joining_a_running_job_is_never_refused_by_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Attaching to work already paid for adds no cost, so the cap mustn't bite."""
    _with_limit(monkeypatch, 0)  # the emergency brake, fully on
    session = _ScriptedSession(
        cached=False, jobs_today=9_999, inflight=[_job("queued", age_seconds=60)]
    )
    dispatcher = _RecordingDispatcher()
    svc = JobService(session=as_session(session), dispatcher=dispatcher)

    job_id, status, _ = await svc.create_or_reuse(
        "a" * 64, get_settings().default_model_id
    )

    assert job_id == "live-job"
    assert status is JobStatus.QUEUED
    assert dispatcher.calls == []


async def test_a_job_past_the_dispatch_deadline_is_abandoned_not_joined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Past the deadline nothing is coming. Joining it would hang the visitor
    forever, which is how seven orphaned rows accumulated before this existed.
    """
    _with_limit(monkeypatch, 15)
    stale = _job("queued", age_seconds=3600, job_id="corpse")
    session = _ScriptedSession(cached=False, jobs_today=0, inflight=[stale])
    dispatcher = _RecordingDispatcher()
    svc = JobService(session=as_session(session), dispatcher=dispatcher)

    job_id, status, cached = await svc.create_or_reuse(
        "a" * 64, get_settings().default_model_id
    )

    assert job_id != "corpse", "a dead job must not be handed back"
    assert status is JobStatus.QUEUED
    assert cached is False
    assert len(dispatcher.calls) == 1, "the work still needs doing"
    assert stale.status == JobStatus.ERROR.value
    assert stale.error is not None and "Abandoned" in stale.error
    assert stale.finished_at is not None


class _LosesTheRaceSession(_ScriptedSession):
    """
    Nothing is live when checked, but another request inserts a live job
    before this one commits, so the partial unique index refuses the insert.
    """

    def __init__(self, winner: Job) -> None:
        super().__init__(cached=False, jobs_today=0)
        self.winner = winner
        self.rolled_back = False

    async def commit(self) -> None:
        if not self.rolled_back:
            raise IntegrityError("INSERT INTO jobs", {}, Exception("duplicate key"))

    async def rollback(self) -> None:
        self.rolled_back = True
        self.inflight = [self.winner]  # the re-check now sees the winner


async def test_losing_the_insert_race_joins_the_winner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Two requests within milliseconds both see nothing running. The database
    lets only one live job in; the loser must hand back the winner's job,
    not a 500, and must not enqueue a second scoring run.
    """
    _with_limit(monkeypatch, 15)
    session = _LosesTheRaceSession(_job("queued", age_seconds=0, job_id="winner"))
    dispatcher = _RecordingDispatcher()
    svc = JobService(session=as_session(session), dispatcher=dispatcher)

    job_id, status, cached = await svc.create_or_reuse(
        "a" * 64, get_settings().default_model_id
    )

    assert job_id == "winner"
    assert status is JobStatus.QUEUED
    assert cached is False
    assert dispatcher.calls == [], "the loser must not dispatch"

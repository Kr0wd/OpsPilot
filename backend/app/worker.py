"""Background worker for durable investigation runs: `python -m app.worker`.

Polls the database for pending investigations, runs them, and on every tick recovers runs whose worker died and
recovery actions left `executing` by a crash. Any number of workers may run at once: claims are compare-and-set.
SIGTERM/SIGINT stop it after the current run; a run interrupted by a hard kill is recovered by its expired lease."""

import os
import signal
import threading
import uuid

from sqlalchemy.orm import Session, sessionmaker

from app import observability as obs
from app.agent import runs
from app.agent.llm import LLM, LLMError, get_llm
from app.config import Settings, get_settings
from app.db import get_engine
from app.recovery.service import recover_stuck_actions
from app.recovery.verification import poll_due
from app.telemetry.base import TelemetrySource
from app.telemetry.stack import StackTelemetrySource


def policy_from(settings: Settings) -> runs.RunPolicy:
    return runs.RunPolicy(settings.investigation_lease_s, settings.investigation_max_attempts,
                          settings.investigation_retry_backoff_s)


def run_once(maker: sessionmaker[Session], source: TelemetrySource, llm_factory, worker_id: str,
             settings: Settings) -> bool:
    """One tick: recover, then claim and run at most one investigation. True if a run was executed."""
    policy = policy_from(settings)
    with maker() as s:
        n = runs.recover_stale(s, policy)
        m = recover_stuck_actions(s, settings.action_stale_s)
        if n or m:
            obs.log.warning("recovered %d stale investigation(s), %d interrupted action(s)", n, m)
    with maker() as s:  # post-action verification attempts that are due (durable: the schedule is in the database)
        v = poll_due(s, source, frozenset(settings.simulator_urls))
        if v:
            obs.log.info("ran %d verification attempt(s)", v)
    try:
        llm: LLM = llm_factory()
    except LLMError as e:  # leave work queued rather than burning attempts on a misconfiguration
        obs.log.error("LLM unavailable, not claiming work: %s", e)
        return False
    with maker() as s:
        inv = runs.claim(s, worker_id, policy)
        inv_id = inv.id if inv else None
    if inv_id is None:
        return False
    outcome = runs.execute(maker, inv_id, worker_id, source, llm, policy)
    obs.log.info("investigation %s -> %s (worker %s)", inv_id, outcome, worker_id)
    return True


def main() -> None:
    settings = get_settings()
    shutdown = obs.setup(settings.otlp_endpoint)
    worker_id = f"worker-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    maker = sessionmaker(get_engine(), expire_on_commit=False)
    source = StackTelemetrySource.from_settings(settings)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    obs.log.info("worker %s started", worker_id)
    try:
        while not stop.is_set():
            try:
                busy = run_once(maker, source, lambda: get_llm(settings), worker_id, settings)
            except Exception:  # noqa: BLE001 - a bad tick (e.g. database blip) must not kill the worker
                obs.log.exception("worker tick failed")
                busy = False
            if not busy:
                stop.wait(settings.worker_poll_s)
    finally:
        obs.log.info("worker %s stopping", worker_id)
        shutdown()


if __name__ == "__main__":
    main()

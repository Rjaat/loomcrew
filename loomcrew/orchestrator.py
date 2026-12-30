"""Orchestrator: the run state machine that drives the whole crew.

Stages:  plan -> collect (fetch -> extract -> verify -> [repair loop]) -> aggregate

Every stage transition, tool call, retry, and failure is appended to the run
trace (in memory + optionally persisted), which is what the UI renders and
what judges inspect as "agent traces". All external dependencies are
injected, so the entire state machine runs under pytest with fakes.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from . import agents
from .extractor import FakeExtractor  # noqa: F401  (re-exported for tests)
from .guardrails import (
    MAX_REPAIR_ROUNDS,
    MAX_URLS_PER_RUN,
    RUN_TIMEOUT_S,
    GuardViolation,
    RunBudget,
)
from .llm import LLMClient


@dataclass
class Run:
    id: str
    goal: str
    urls: list
    schema_pref: str
    status: str = "queued"        # queued|planning|collecting|aggregating|done|failed|timeout
    trace: list = field(default_factory=list)
    tasks: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    created: float = field(default_factory=time.time)
    finished: float | None = None
    error: str = ""

    def to_dict(self, include_tasks: bool = True) -> dict:
        d = {
            "id": self.id,
            "goal": self.goal,
            "status": self.status,
            "trace": self.trace[-200:],
            "stats": self.stats,
            "created": self.created,
            "elapsed_s": round((self.finished or time.time()) - self.created, 1),
            "error": self.error,
        }
        if include_tasks:
            d["tasks"] = [
                {
                    "url": t.url,
                    "schema": t.schema,
                    "reason": t.reason,
                    "status": t.status,
                    "valid": t.valid,
                    "fabrication": t.fabrication,
                    "repairs": t.repairs,
                    "error": t.error,
                    "data": t.data if t.status == "ok" else None,
                }
                for t in self.tasks
            ]
        return d


class Orchestrator:
    def __init__(
        self,
        extractor,
        llm: LLMClient | None = None,
        fetch_fn: Callable[[str], str] | None = None,
        search_fn: Callable[[str, int], list] | None = None,
        budget: RunBudget | None = None,
        now: Callable[[], float] = time.time,
        persist: Callable[[Run], None] | None = None,
    ):
        self.extractor = extractor
        self.llm = llm if llm is not None else LLMClient()
        self._fetch = fetch_fn
        self._search = search_fn
        self.budget = budget or RunBudget()
        self._now = now
        self._persist = persist

    # -- stage helpers -----------------------------------------------------
    def _fetch_page(self, url: str) -> str:
        if self._fetch is not None:
            return self._fetch(url)
        from .fetch import fetch_page

        return fetch_page(url)

    def _do_search(self, query: str, n: int) -> list:
        if self._search is not None:
            return self._search(query, n)
        from .search import search

        return search(query, n)

    def _trace(self, run: Run, agent: str, action: str, detail: str = "") -> None:
        run.trace.append({"t": round(self._now() - run.created, 2), "agent": agent, "action": action, "detail": detail[:300]})
        if self._persist:
            try:
                self._persist(run)
            except Exception:
                pass  # persistence must never break a run

    def _expired(self, run: Run) -> bool:
        return self._now() - run.created > RUN_TIMEOUT_S

    # -- the run ------------------------------------------------------------
    def execute(self, run: Run) -> Run:
        run.status = "planning"
        self._trace(run, "orchestrator", "run_started", f"goal={run.goal[:120]}")
        try:
            tasks = agents.plan_tasks(
                goal=run.goal,
                urls=run.urls,
                schema_pref=run.schema_pref,
                max_urls=min(MAX_URLS_PER_RUN, len(run.urls) if run.urls else MAX_URLS_PER_RUN),
                llm=self.llm,
                search_fn=self._do_search,
                trace=lambda a, act, d="": self._trace(run, a, act, d),
            )
            run.tasks = tasks
            if not tasks:
                run.status = "failed"
                run.error = "planner found no candidate pages"
                self._trace(run, "orchestrator", "run_failed", run.error)
                return self._finish(run)

            run.status = "collecting"
            for i, task in enumerate(tasks):
                if self._expired(run):
                    run.status = "timeout"
                    run.error = f"run exceeded {RUN_TIMEOUT_S}s"
                    self._trace(run, "orchestrator", "run_timeout", run.error)
                    return self._finish(run)
                self._collect_task(run, i, task)

            run.status = "aggregating"
            run.stats = agents.aggregate(run.tasks)
            run.stats["llm"] = {
                "degraded": self.llm.degraded,
                "degraded_reason": self.llm.degraded_reason,
                **self.llm.stats,
            }
            run.stats["budget"] = self.budget.remaining()
            run.status = "done"
            self._trace(
                run,
                "aggregator",
                "dataset_ready",
                f"{len(run.stats['rows'])} rows, {run.stats['schema_valid']} schema-valid, "
                f"mean fabrication {run.stats['mean_fabrication']}",
            )
        except GuardViolation as e:
            run.status = "failed"
            run.error = str(e)
            self._trace(run, "orchestrator", "guard_violation", str(e))
        except Exception as e:  # noqa: BLE001 — recorded, never swallowed silently
            run.status = "failed"
            run.error = f"{type(e).__name__}: {e}"[:300]
            self._trace(run, "orchestrator", "run_failed", run.error)
        return self._finish(run)

    def _collect_task(self, run: Run, i: int, task) -> None:
        label = f"task {i + 1}/{len(run.tasks)}"
        # 1. fetch
        try:
            text = self._fetch_page(task.url)
            task.source_chars = len(text)
            task.status = "fetched"
            self._trace(run, "fetcher", "fetched", f"{label}: {task.url[:90]} ({len(text)} chars)")
        except Exception as e:
            task.status = "failed"
            task.error = f"{type(e).__name__}: {e}"[:200]
            self._trace(run, "fetcher", "fetch_failed", f"{label}: {task.error}")
            return

        # 2. extract -> verify -> repair loop
        schema = agents.SCHEMAS[task.schema]
        feedback = None
        for round_i in range(MAX_REPAIR_ROUNDS + 1):
            if self._expired(run):
                task.status = "failed"
                task.error = "run timeout during extraction"
                self._trace(run, "extractor", "timeout", f"{label}: run timeout")
                return
            try:
                raw, obj = self.extractor.extract(text, schema, feedback=feedback)
            except Exception as e:
                task.status = "failed"
                task.error = f"extractor: {type(e).__name__}: {e}"[:200]
                self._trace(run, "extractor", "extract_failed", f"{label}: {task.error}")
                return
            task.raw = raw[:600]
            task.status = "extracted"
            if obj is not None:
                task.data = obj
            self._trace(
                run,
                "extractor",
                "extracted",
                f"{label}: {task.schema} round {round_i + 1}"
                + (f" (repair {round_i})" if round_i else ""),
            )

            vr = agents.verify(obj, task.schema, text)
            task.schema_errors = vr.schema_errors
            task.unsupported = vr.unsupported
            task.fabrication = vr.fabrication
            if vr.valid and not vr.unsupported:
                task.valid, task.status = True, "ok"
                self._trace(
                    run, "verifier", "passed",
                    f"{label}: schema-valid, 0 unsupported fields (fabrication {vr.fabrication})",
                )
                return
            # failed verification -> repair round (unless budget exhausted)
            if round_i >= MAX_REPAIR_ROUNDS:
                task.status = "ok" if vr.valid else "failed"
                task.valid = vr.valid
                task.error = "" if vr.valid else "schema-invalid after max repairs"
                self._trace(
                    run, "verifier", "exhausted",
                    f"{label}: {len(vr.schema_errors)} schema errors, "
                    f"{len(vr.unsupported)} unsupported fields after {MAX_REPAIR_ROUNDS} repairs",
                )
                return
            task.repairs += 1
            self._trace(
                run, "verifier", "rejected",
                f"{label}: {len(vr.schema_errors)} schema errors, "
                f"{len(vr.unsupported)} unsupported -> repair round {task.repairs}",
            )
            feedback = agents.repair_instructions(vr, task.schema, text, self.llm, lambda a, x, d="": self._trace(run, a, x, d))

        # unreachable in practice (loop returns), kept for safety
        task.status = "failed"
        task.error = "repair loop exited unexpectedly"

    def _finish(self, run: Run) -> Run:
        run.finished = self._now()
        if self._persist:
            try:
                self._persist(run)
            except Exception:
                pass
        return run
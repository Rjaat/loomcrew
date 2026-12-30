"""Orchestrator state machine under fakes: no GPU, no network, deterministic.

Covers: happy path, verify->repair loop, repair exhaustion, fetch failure
isolation, planner degradation (LLM down), Tavily discovery with SSRF
rejection, aggregator dedupe, and run timeout.
"""
import json

import pytest

from loomcrew import agents
from loomcrew.extractor import FakeExtractor
from loomcrew.orchestrator import Orchestrator, Run
from loomcrew.schemas import SCHEMAS

JOB_PAGE = """
Senior Python Backend Engineer at Acme Corp
Location: Berlin, Germany (hybrid)
Salary: €60-80K per year
Employment type: Full-time
Requirements: 5+ years Python, FastAPI, PostgreSQL, Docker
"""

GOOD_JOB = json.dumps(
    {
        "title": "Senior Python Backend Engineer",
        "company": "Acme Corp",
        "location": "Berlin, Germany",
        "salary_min": 60000,
        "salary_max": 80000,
        "salary_currency": "EUR",
        "salary_period": "annual",
        "employment_type": "full_time",
        "requirements": ["5+ years Python", "FastAPI", "PostgreSQL", "Docker"],
    }
)

FABRICATED_JOB = json.dumps(
    {
        "title": "Senior Python Backend Engineer",
        "company": "Acme Corp",
        "location": "Berlin, Germany",
        "salary_min": 60000,
        "salary_max": 95000,  # page says 80K -> grounding must reject
        "salary_currency": "EUR",
        "salary_period": "annual",
        "employment_type": "full_time",
        "requirements": ["5+ years Python"],
    }
)

JOB_URL = "https://careers.acme.example/senior-python"


class FakeLLM:
    def __init__(self, available=True, plan=None, critique="set salary_max to null"):
        self._available = available
        self.plan = plan
        self.critique = critique
        self.calls = []
        self.degraded = not available
        self.degraded_reason = "" if available else "test"
        self.stats = {"calls": 0, "retries": 0, "fallbacks": 0, "tokens": 0}

    @property
    def available(self):
        return self._available

    def chat_json(self, messages, max_tokens=1200):
        self.calls.append(("json", messages[-1]["content"][:80]))
        self.stats["calls"] += 1
        return self.plan

    def chat(self, messages, max_tokens=1200, temperature=0.2):
        self.calls.append(("chat", messages[-1]["content"][:80]))
        self.stats["calls"] += 1
        return self.critique


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


def make_orchestrator(extractor, llm, pages, clock=None, search_results=None):
    def fetch(url):
        if url not in pages:
            raise RuntimeError(f"no scripted page for {url}")
        return pages[url]

    def search(query, n):
        return search_results or []

    return Orchestrator(
        extractor=extractor,
        llm=llm,
        fetch_fn=fetch,
        search_fn=search,
        now=clock or Clock(),
    )


def new_run(urls=None, schema="job", goal="collect python jobs"):
    r = Run(
        id="test00000001", goal=goal,
        urls=[JOB_URL] if urls is None else urls,
        schema_pref=schema, created=0.0,
    )
    return r


# ---------------------------------------------------------------- happy path
def test_happy_path_single_task():
    orch = make_orchestrator(FakeExtractor({"job": [GOOD_JOB]}), FakeLLM(), {JOB_URL: JOB_PAGE})
    run = orch.execute(new_run())
    assert run.status == "done"
    t = run.tasks[0]
    assert t.status == "ok" and t.valid and t.repairs == 0
    assert run.stats["ok"] == 1 and run.stats["schema_valid"] == 1
    assert len(run.stats["rows"]) == 1
    agents_names = {e["agent"] for e in run.trace}
    assert {"planner", "fetcher", "extractor", "verifier", "aggregator"} <= agents_names


def test_trace_records_every_stage():
    orch = make_orchestrator(FakeExtractor({"job": [GOOD_JOB]}), FakeLLM(), {JOB_URL: JOB_PAGE})
    run = orch.execute(new_run())
    actions = [(e["agent"], e["action"]) for e in run.trace]
    assert ("orchestrator", "run_started") in actions
    assert ("fetcher", "fetched") in actions
    assert ("extractor", "extracted") in actions
    assert ("verifier", "passed") in actions
    assert ("aggregator", "dataset_ready") in actions


# ------------------------------------------------------------- repair loop
def test_repair_loop_fixes_fabrication():
    orch = make_orchestrator(
        FakeExtractor({"job": [FABRICATED_JOB, GOOD_JOB]}),
        FakeLLM(critique="set salary_max to 80000; the page says €60-80K"),
        {JOB_URL: JOB_PAGE},
    )
    run = orch.execute(new_run())
    t = run.tasks[0]
    assert t.status == "ok" and t.valid and t.repairs == 1
    pairs = [(e["agent"], e["action"]) for e in run.trace]
    assert ("verifier", "rejected") in pairs
    assert ("repair", "critique") in pairs
    # the second extraction saw the critic's feedback
    assert "salary_max" in orch.extractor.calls[1]["feedback"]


def test_repair_exhaustion_marks_failed():
    orch = make_orchestrator(
        FakeExtractor({"job": [FABRICATED_JOB]}),  # last entry repeats
        FakeLLM(),
        {JOB_URL: JOB_PAGE},
    )
    run = orch.execute(new_run())
    t = run.tasks[0]
    from loomcrew.guardrails import MAX_REPAIR_ROUNDS

    assert t.repairs == MAX_REPAIR_ROUNDS
    assert ("verifier", "exhausted") in [(e["agent"], e["action"]) for e in run.trace]
    # schema-valid but fabricated fields -> honest ok with fabrication reported
    assert t.status == "ok" and t.fabrication > 0


def test_unparseable_output_with_page():
    orch = make_orchestrator(
        FakeExtractor({"job": ["sorry, I can't do this", GOOD_JOB]}),
        FakeLLM(),
        {JOB_URL: JOB_PAGE},
    )
    run = orch.execute(new_run())
    t = run.tasks[0]
    assert t.status == "ok" and t.repairs == 1


# ------------------------------------------------------------ failure modes
def test_fetch_failure_isolated_and_run_continues():
    other = "https://boards.example.com/other-job"
    pages = {JOB_URL: JOB_PAGE, other: JOB_PAGE}

    def fetch(url):
        if url == JOB_URL:
            raise RuntimeError("network down")
        return pages[url]

    orch2 = Orchestrator(
        extractor=FakeExtractor({"job": [GOOD_JOB]}),
        llm=FakeLLM(),
        fetch_fn=fetch,
        search_fn=lambda q, n: [],
        now=Clock(),
    )
    run = orch2.execute(new_run(urls=[JOB_URL, other]))
    assert run.status == "done"
    assert run.tasks[0].status == "failed" and "network down" in run.tasks[0].error
    assert run.tasks[1].status == "ok"
    assert run.stats["failed"] == 1 and run.stats["ok"] == 1


def test_extractor_crash_recorded_not_raised():
    class Boom:
        def extract(self, text, schema, feedback=None):
            raise RuntimeError("CUDA OOM")

    orch = make_orchestrator(Boom(), FakeLLM(), {JOB_URL: JOB_PAGE})
    run = orch.execute(new_run())
    assert run.status == "done"  # run completes; the task is the failure unit
    assert run.tasks[0].status == "failed"
    assert "CUDA OOM" in run.tasks[0].error


# ------------------------------------------------------------- planner paths
def test_planner_degrades_without_llm():
    llm = FakeLLM(available=False)
    orch = make_orchestrator(FakeExtractor({"job": [GOOD_JOB]}), llm, {JOB_URL: JOB_PAGE})
    run = orch.execute(new_run(urls=[JOB_URL], schema="auto"))
    assert run.tasks[0].schema == "job"  # keyword heuristic on "careers...jobs"
    assert ("planner", "classify") in [(e["agent"], e["action"]) for e in run.trace]
    assert run.status == "done"


def test_planner_discovery_with_ssrf_rejection(monkeypatch):
    import loomcrew.guardrails as gr

    # DNS is unavailable in the test sandbox; keep the IP-range policy intact
    # (private/link-local hosts must still be rejected) but skip resolution.
    monkeypatch.setattr(
        gr, "host_is_public",
        lambda host: not host.startswith(("169.254.", "10.", "192.168.", "127.", "0.")),
    )
    found = "https://boards.example.com/python-jobs"
    plan = [
        {"url": found, "schema": "job", "reason": "job board page"},
        {"url": "http://169.254.169.254/latest/meta-data/", "schema": "job", "reason": "evil"},
    ]
    llm = FakeLLM(plan=plan)
    orch = make_orchestrator(
        FakeExtractor({"job": [GOOD_JOB]}),
        llm,
        {found: JOB_PAGE},
        search_results=[
            {"url": found, "title": "Python jobs", "content": "hiring python engineers now"},
            {"url": "http://169.254.169.254/x", "title": "meta", "content": ""},
        ],
    )
    run = orch.execute(new_run(urls=[], schema="auto", goal="python engineer jobs"))
    assert len(run.tasks) == 1  # private URL rejected by planner guard
    assert ("planner", "reject") in [(e["agent"], e["action"]) for e in run.trace]
    assert run.status == "done"


def test_discovery_without_results_fails_cleanly():
    orch = make_orchestrator(
        FakeExtractor({"job": [GOOD_JOB]}), FakeLLM(), {}, search_results=[]
    )
    run = orch.execute(new_run(urls=[], schema="auto"))
    assert run.status == "failed"
    assert "no candidate pages" in run.error


# ------------------------------------------------------------- aggregation
def test_aggregator_dedupes_identical_records():
    other = "https://boards.example.com/duplicate"
    orch = make_orchestrator(
        FakeExtractor({"job": [GOOD_JOB]}), FakeLLM(), {JOB_URL: JOB_PAGE, other: JOB_PAGE}
    )
    run = orch.execute(new_run(urls=[JOB_URL, other]))
    assert run.stats["duplicates_dropped"] == 1
    assert len(run.stats["rows"]) == 1


# ---------------------------------------------------------------- timeouts
def test_default_tools_used_when_no_overrides(monkeypatch):
    """Regression: instance attrs self._fetch/self._search must not shadow the
    default tool wrappers when no overrides are injected (the production path)."""
    import loomcrew.fetch as fetch_mod
    import loomcrew.search as search_mod

    monkeypatch.setattr(
        search_mod,
        "search",
        lambda q, n: [{"url": JOB_URL, "title": "Python jobs", "content": "careers jobs hiring python"}],
    )
    monkeypatch.setattr(fetch_mod, "fetch_page", lambda url: JOB_PAGE)
    orch = Orchestrator(
        extractor=FakeExtractor({"job": [GOOD_JOB]}),
        llm=FakeLLM(available=False),
        now=Clock(),
    )
    run = orch.execute(new_run(urls=[]))
    assert run.status == "done"
    assert run.tasks[0].status == "ok" and run.tasks[0].schema == "job"


def test_run_timeout_stops_collection():
    clock = Clock()
    other = "https://boards.example.com/second"
    orch = make_orchestrator(
        FakeExtractor({"job": [GOOD_JOB]}), FakeLLM(), {JOB_URL: JOB_PAGE, other: JOB_PAGE}, clock=clock
    )
    run = new_run(urls=[JOB_URL, other])
    # burn the whole budget during planning so collection never starts
    clock.advance(901)
    run = orch.execute(run)
    assert run.status == "timeout"
    assert "900" in run.error
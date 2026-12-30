"""Loom Crew — live deployment (Modal).

An autonomous multi-agent crew: give it a goal (and optionally URLs), and it
plans, discovers pages, fetches, extracts with a fine-tuned specialist model,
verifies every field against the page text, repairs failures, and delivers a
deduped, schema-checked dataset — with a full agent trace.

Deploy:
    modal deploy app.py

Secrets (Modal):
    huggingface-secret    HF token (public adapter download)
    firecrawl-secret       FIRECRAWL_API_KEY (fetch tool)
    loomcrew-llm-secret     OPENROUTER_API_KEY (planner + repair-critic agents)
    TAVILY_API_KEY is read from loomcrew-llm-secret too (discovery tool)

State:
    volume  loomcrew-runs   /mnt/loom/runs/*.json + datasets/*.jsonl|.csv
    dict    loomcrew-state  global daily run counter

Limits: 5 req/5min + 30/hour per IP; 60 runs/UTC day globally; per run
<= 6 URLs, <= 24 LLM calls, <= 80k tokens, <= 900s wall clock.

NOTE: no `from __future__ import annotations` here on purpose — FastAPI must
resolve the `Request` annotation eagerly; lazy string annotations would make
it fall back to treating `request` as a query parameter.
"""

import threading

import modal

app = modal.App("loomcrew")

image = (
    modal.Image.from_registry("public.ecr.aws/whitecircle/halo:hopper-1.3.0")
    .entrypoint([])
    .run_commands("pip install --quiet fastapi")
    .env({"PYTHONPATH": "/app"})
    .add_local_dir("loomcrew", remote_path="/app/loomcrew")
    .add_local_file("ui.html", remote_path="/app/ui.html")
)

volume = modal.Volume.from_name("loomcrew-runs", create_if_missing=True)
state = modal.Dict.from_name("loomcrew-state", create_if_missing=True)

PUBLIC_IP_SHORT = (5, 300)
PUBLIC_IP_HOUR = (30, 3600)
PUBLIC_RUNS_PER_DAY = 60
MAX_CONCURRENT_RUNS = 2
RUNS_DIR = "/mnt/loom/runs"
DATASETS_DIR = "/mnt/loom/datasets"
UI_FILE = "/app/ui.html"

STATE: dict = {"extractor": None, "gpu_lock": None, "runs": None, "queue": None}


def _today() -> str:
    import time

    return time.strftime("%Y-%m-%d", time.gmtime())


@app.function(
    image=image,
    gpu="L4",
    volumes={"/mnt/loom": volume},
    secrets=[
        modal.Secret.from_name("huggingface-secret"),
        modal.Secret.from_name("firecrawl-secret"),
        modal.Secret.from_name("loomcrew-llm-secret"),
    ],
    timeout=3600,
    scaledown_window=300,
    max_containers=1,
)
@modal.asgi_app()
def web():
    import asyncio
    import json as _json
    import os
    import time
    import uuid
    from collections import defaultdict, deque
    from pathlib import Path

    from fastapi import FastAPI, Request
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

    from loomcrew.guardrails import (
        MAX_BODY_BYTES,
        MAX_GOAL_LEN,
        MAX_URLS_PER_RUN,
        PUBLIC_IP_HOUR,
        PUBLIC_IP_SHORT,
        PUBLIC_RUNS_PER_DAY,
        RunBudget,
        check_body_size,
        check_url,
    )
    from loomcrew.llm import LLMClient
    from loomcrew.orchestrator import Orchestrator, Run

    api = FastAPI(title="Loom Crew")
    hits: dict[str, deque] = defaultdict(deque)

    if STATE["runs"] is None:
        STATE["runs"] = {}
        STATE["tasks"] = set()
        STATE["gpu_lock"] = threading.Lock()
        os.makedirs(RUNS_DIR, exist_ok=True)
        os.makedirs(DATASETS_DIR, exist_ok=True)
        STATE["queue"] = asyncio.Semaphore(MAX_CONCURRENT_RUNS)

    runs: dict = STATE["runs"]

    # -- persistence --------------------------------------------------------
    _last_commit = [0.0]

    def persist(run: Run) -> None:
        """Atomic full-state snapshot after every trace event.

        Commits the volume at most every 10 s so mid-run snapshots survive
        container death (Modal volumes are container-local until committed).
        """
        path = f"{RUNS_DIR}/{run.id}.json"
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(run.to_dict(), f, ensure_ascii=False)
        os.replace(tmp, path)
        import time as _time

        if _time.time() - _last_commit[0] > 10:
            _last_commit[0] = _time.time()
            try:
                volume.commit()
            except Exception:
                pass

    def load_run(run_id: str):
        r = runs.get(run_id)
        if r is not None:
            return r
        path = f"{RUNS_DIR}/{run_id}.json"
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as f:
                d = _json.load(f)
            from loomcrew.agents import Task

            r = Run(
                id=d["id"], goal=d["goal"], urls=[], schema_pref="auto",
                status=d["status"], trace=d.get("trace", []),
                created=d.get("created", 0.0), error=d.get("error", ""),
            )
            # rebuild a terminal timestamp so elapsed stays correct after reload
            if d.get("elapsed_s") and d["status"] in ("done", "failed", "timeout"):
                r.finished = d["created"] + d["elapsed_s"]
            r.stats = d.get("stats", {})
            # restore task summaries so reloaded runs stay inspectable
            for t in d.get("tasks", []):
                r.tasks.append(Task(
                    url=t.get("url", ""), schema=t.get("schema", ""),
                    reason=t.get("reason", ""), status=t.get("status", ""),
                    valid=bool(t.get("valid")), fabrication=t.get("fabrication") or 0.0,
                    repairs=int(t.get("repairs") or 0), error=t.get("error", ""),
                    data=t.get("data"),
                ))
            runs[run_id] = r
            return r
        except Exception:
            return None

    # -- GPU-serialised extractor -------------------------------------------
    def get_extractor():
        if STATE["extractor"] is None:
            from loomcrew.extractor import GpuExtractor

            STATE["extractor"] = GpuExtractor()
        return STATE["extractor"]

    class LockedExtractor:
        """One GPU, one generation at a time (same contract as GpuExtractor)."""

        def extract(self, text, schema, feedback=None):
            with STATE["gpu_lock"]:
                return get_extractor().extract(text, schema, feedback=feedback)

    # -- rate limiting -------------------------------------------------------
    def client_ip(request: Request) -> str:
        forwarded = request.headers.get("x-forwarded-for") or ""
        return (
            forwarded.split(",")[0].strip()
            or (request.client.host if request.client else "unknown")
        )

    def rate_error(message: str, retry: int = 60) -> JSONResponse:
        return JSONResponse(
            {"error": message}, status_code=429, headers={"Retry-After": str(retry)}
        )

    def ip_error(ip: str):
        now = time.time()
        q = hits[ip]
        while q and now - q[0] > PUBLIC_IP_HOUR[1]:
            q.popleft()
        if sum(1 for t in q if now - t <= PUBLIC_IP_SHORT[1]) >= PUBLIC_IP_SHORT[0]:
            return rate_error(f"rate limit: {PUBLIC_IP_SHORT[0]} requests / "
                              f"{PUBLIC_IP_SHORT[1] // 60} min per IP", PUBLIC_IP_SHORT[1])
        if len(q) >= PUBLIC_IP_HOUR[0]:
            return rate_error(f"hourly limit reached ({PUBLIC_IP_HOUR[0]}/hour)", 600)
        return None

    def bump_global() :
        today = _today()
        try:
            if state.get("date") != today:
                state["date"] = today
                state["count"] = 0
            if int(state.get("count", 0)) >= PUBLIC_RUNS_PER_DAY:
                return rate_error("daily demo budget reached; try tomorrow (UTC)", 3600)
            state["count"] = int(state.get("count", 0)) + 1
        except Exception:
            pass
        return None

    # -- run execution ---------------------------------------------------------
    async def run_background(run: Run) -> None:
        queue: asyncio.Semaphore = STATE["queue"]
        async with queue:
            try:
                orch = Orchestrator(
                    extractor=LockedExtractor(),
                    llm=LLMClient(budget=RunBudget()),
                    persist=persist,
                )
                await asyncio.to_thread(orch.execute, run)
                # dataset artifacts
                stats = run.stats or {}
                rows = stats.get("rows", [])
                if rows:
                    try:
                        with open(f"{DATASETS_DIR}/{run.id}.jsonl", "w", encoding="utf-8") as f:
                            for row in rows:
                                f.write(_json.dumps(row, ensure_ascii=False) + "\n")
                        with open(f"{DATASETS_DIR}/{run.id}.csv", "w", encoding="utf-8") as f:
                            import csv

                            w = csv.writer(f)
                            w.writerow(["url", "schema", "valid", "fabrication", "repairs", "data_json"])
                            for row in rows:
                                w.writerow([row["url"], row["schema"], row["valid"],
                                            row["fabrication"], row["repairs"],
                                            _json.dumps(row["data"], ensure_ascii=False)])
                    except Exception:
                        pass
            except Exception as e:  # noqa: BLE001 — last-resort recording
                run.status = "failed"
                run.error = f"background: {type(e).__name__}: {e}"[:300]
            persist(run)
            try:
                volume.commit()
            except Exception:
                pass

    # -- routes -----------------------------------------------------------------
    @api.get("/", response_class=HTMLResponse)
    def index():
        return Path(UI_FILE).read_text()

    @api.get("/health")
    def health():
        used = 0
        try:
            if state.get("date") == _today():
                used = int(state.get("count", 0))
        except Exception:
            pass
        return {
            "build": "v8",
            "ready": STATE["extractor"] is not None,
            "gpu": "L4",
            "runs_today": used,
            "runs_daily_cap": PUBLIC_RUNS_PER_DAY,
            "runs_in_memory": len(runs),
        }

    @api.post("/runs")
    async def create_run(request: Request):
        if int(request.headers.get("content-length") or 0) > MAX_BODY_BYTES:
            return JSONResponse({"error": "request body too large"}, status_code=413)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "expected a JSON object"}, status_code=400)

        goal = str(body.get("goal") or "").strip()
        if not goal:
            return JSONResponse({"error": "goal is required"}, status_code=400)
        if len(goal) > MAX_GOAL_LEN:
            return JSONResponse({"error": f"goal must be <= {MAX_GOAL_LEN} chars"}, status_code=400)

        raw_urls = body.get("urls") or []
        if isinstance(raw_urls, str):
            raw_urls = [u for u in raw_urls.splitlines() if u.strip()]
        if not isinstance(raw_urls, list) or len(raw_urls) > MAX_URLS_PER_RUN:
            return JSONResponse(
                {"error": f"urls must be a list of <= {MAX_URLS_PER_RUN} entries"}, status_code=400
            )
        urls = []
        for u in raw_urls:
            try:
                urls.append(check_url(str(u).strip()))
            except Exception as e:
                return JSONResponse({"error": f"bad url {str(u)[:60]!r}: {e}"}, status_code=400)

        schema = str(body.get("schema") or "auto").strip().lower()

        err = ip_error(client_ip(request))
        if err:
            return err
        err = bump_global()
        if err:
            return err
        hits[client_ip(request)].append(time.time())

        run = Run(
            id=uuid.uuid4().hex[:12],
            goal=goal,
            urls=urls,
            schema_pref=schema,
            status="queued",
        )
        runs[run.id] = run
        persist(run)
        task = asyncio.create_task(run_background(run))
        STATE["tasks"].add(task)
        task.add_done_callback(STATE["tasks"].discard)
        return JSONResponse({"run_id": run.id, "status": run.status}, status_code=202)

    @api.get("/runs")
    def list_runs():
        out = []
        for r in sorted(runs.values(), key=lambda x: x.created, reverse=True)[:20]:
            out.append({
                "id": r.id, "goal": r.goal[:120], "status": r.status,
                "elapsed_s": round((r.finished or time.time()) - r.created, 1),
                "tasks": len(r.tasks),
            })
        # also surface runs persisted on the volume (e.g. after a container restart)
        try:
            known = {r["id"] for r in out}
            vol = []
            for name in sorted(os.listdir(RUNS_DIR), reverse=True):
                if not name.endswith(".json") or len(vol) >= 20:
                    continue
                rid = name[: -len(".json")]
                if rid in known:
                    continue
                r = load_run(rid)
                if r is None:
                    continue
                vol.append({
                    "id": r.id, "goal": r.goal[:120], "status": r.status,
                    "elapsed_s": round(r.finished - r.created, 1) if r.finished else None,
                    "tasks": len(r.tasks),
                })
                known.add(rid)
            out.extend(vol)
        except Exception:
            pass
        return {"runs": out[:20]}

    @api.get("/runs/{run_id}")
    def get_run(run_id: str):
        r = load_run(run_id)
        if r is None:
            return JSONResponse({"error": "run not found"}, status_code=404)
        return r.to_dict()

    @api.get("/runs/{run_id}/dataset")
    def dataset_jsonl(run_id: str):
        path = f"{DATASETS_DIR}/{run_id}.jsonl"
        if not os.path.exists(path):
            return JSONResponse({"error": "dataset not ready"}, status_code=404)
        return FileResponse(path, media_type="application/jsonl",
                            filename=f"loomcrew-{run_id}.jsonl")

    @api.get("/runs/{run_id}/dataset.csv")
    def dataset_csv(run_id: str):
        path = f"{DATASETS_DIR}/{run_id}.csv"
        if not os.path.exists(path):
            return JSONResponse({"error": "dataset not ready"}, status_code=404)
        return FileResponse(path, media_type="text/csv",
                            filename=f"loomcrew-{run_id}.csv")

    return api
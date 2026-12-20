# Plan: Pyx 10x Runtime Optimization (`perf/pyx-runtime-10x`)

## Goal
Eliminate the two ~10x runtime bottlenecks in `trust-layer` on a separate branch (`perf/pyx-runtime-10x`) without touching `main`, frozen `EVAL.md`, rubrics, or `pyx/tasks/`:

1. **Local / keyless / test runtime (O(N^2) JSONL + regex hot paths):**
   - `pyx/call_log.py`: replace `len(self.read())` on every `CallLog._append` with a `threading.Lock()`-guarded `(st_size, st_mtime_ns)` stat-validated sequence counter. External edits or torn writes invalidate the stat signature and still trigger full `read()` / `TornLogError`. Cache `CHECKER_SOURCE` sha256 by stat signature.
   - `pyx/worker_run.py`: add stat-validated O(1) cache + lock to `AnswerStore.read`/`find`/`append`.
   - `pyx/lessons.py`: add stat-validated O(1) cache + lock to `CandidateStore.read`/`append`.
   - `pyx/replay_client.py`: replace linear scan in `ReplayClient._serve` with a lock-guarded `dict[str, deque[int]]` key index.
   - `isolation/untrusted_guard.py`: pre-compile tag/source regexes, short-circuit injection scan with a combined pattern, and cache `wrap(raw_text, source)` results via bounded LRU (returning fresh `IsolatedEnvelope` instances so callers cannot mutate cached lists).

2. **Live LLM runtime (~10x wall-clock speedup via bounded concurrency + HTTP connection pooling):**
   - `agents/meta_client.py` & `agents/baseten_client.py`: lazily create and reuse a thread-safe `httpx.Client` (keep-alive connection pool) across calls instead of opening a fresh client/TLS handshake per call; guard spend accounting with a lock.
   - `agents/spend_ledger.py` & `agents/tracing.py`: add in-process `threading.Lock()` and thread-local `last_span()` so `RecordingClient._reasoning_tokens()` never reads another thread's span.
   - `pyx/judges.py`: run Judge A and Judge B concurrently and grade `PENDING_JUDGE` criteria concurrently with bounded `ThreadPoolExecutor` (bypassing threads for `ReplayClient` where calls are in-memory), assembling verdicts in exact rubric order.
   - `pyx/worker_run.py`, `pyx/grade_run.py`, `pyx/distill.py`: add bounded `max_workers` concurrency for independent live calls while preserving exact input ordering and deterministic log/store writes.
   - `pyx/phase.py`: thread-safe `Engine`, concurrent live `CYCLE0` / `phase2` arm cells with deterministic output assembly (`decisions.tsv`, `cycle1.tsv`, `contexts.tsv`, `metrics.json`, `summary.md`).

## Verification
- Failing tests first in `evals/test_pyx_runtime_perf.py` covering O(1) stores, torn-log preservation, guard caching, HTTP client reuse, thread-safe logging/ledger, deterministic ordering, and measured mock-latency concurrency speedup.
- Full `python3 -m pytest -q --durations=15` pass (all 357 existing tests + new perf tests) with before/after wall-clock timings.
- Verify `git diff main -- EVAL.md pyx/tasks` is empty and `main` is untouched.

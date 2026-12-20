"""Tests for Pyx 10x runtime optimizations (local O(N^2) fixes + live concurrency + HTTP pooling)."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from agents.baseten_client import BasetenClient
from agents.meta_client import MetaModelClient
from agents.spend_ledger import SpendLedger
from isolation.untrusted_guard import UntrustedDataGuard
from pyx.call_log import CallLog, TornLogError
from pyx.distill import distill_reports
from pyx.grade_run import grade_live
from pyx.judges import grade_answer, judge_criterion
from pyx.lessons import Candidate, CandidateStore, Lesson, Provenance, make_lesson_id
from pyx.worker import WORKER_MODEL, Answer
from pyx.worker_run import AnswerStore, work


@dataclass(frozen=True)
class _FakeResp:
    output_text: str
    input_tokens: int = 10
    output_tokens: int = 5
    cost_usd: float = 0.0001
    model: str = "fake-model"


class _SlowClient:
    """Thread-safe mock client that sleeps latency_s per call and records peak concurrency."""

    def __init__(self, reply: str, latency_s: float = 0.05) -> None:
        self.reply = reply
        self.latency_s = latency_s
        self._lock = threading.Lock()
        self.in_flight = 0
        self.peak_in_flight = 0
        self.calls = 0

    def _call(self, prompt: str, **kwargs: Any) -> _FakeResp:
        with self._lock:
            self.in_flight += 1
            self.calls += 1
            if self.in_flight > self.peak_in_flight:
                self.peak_in_flight = self.in_flight
        try:
            time.sleep(self.latency_s)
            return _FakeResp(output_text=self.reply)
        finally:
            with self._lock:
                self.in_flight -= 1

    def respond(self, prompt: str, **kwargs: Any) -> _FakeResp:
        return self._call(prompt, **kwargs)

    def chat(self, prompt: str, **kwargs: Any) -> _FakeResp:
        return self._call(prompt, **kwargs)


def test_call_log_append_is_o1_and_detects_external_torn_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = CallLog(tmp_path / "calls.jsonl", "run1")
    read_calls = 0
    orig_read = CallLog.read

    def counting_read(self: CallLog) -> List[Dict[str, Any]]:
        nonlocal read_calls
        read_calls += 1
        return orig_read(self)

    monkeypatch.setattr(CallLog, "read", counting_read)

    for i in range(25):
        entry = log.append_judge(
            judge="A", model="m", endpoint="responses", params={}, prompt=f"p{i}",
            reply="PASS", outcome="ok", input_tokens=1, output_tokens=1,
            reasoning_tokens=0, cost_usd=0.0, latency_s=0.01,
        )
        assert entry["seq"] == i

    # O(1) append should NOT re-read the file on every append (at most 1 initial sync).
    assert read_calls <= 1

    # An external torn write must still be detected and raise TornLogError on the next append.
    with log.path.open("a", encoding="utf-8") as fh:
        fh.write('{"broken": true')
    with pytest.raises(TornLogError):
        log.append_judge(
            judge="A", model="m", endpoint="responses", params={}, prompt="p_torn",
            reply="PASS", outcome="ok", input_tokens=1, output_tokens=1,
            reasoning_tokens=0, cost_usd=0.0, latency_s=0.01,
        )


def test_answer_store_and_candidate_store_avoid_repeated_full_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    astore = AnswerStore(tmp_path / "answers.jsonl")
    a_reads = 0
    orig_a_read = AnswerStore.read

    def counting_a_read(self: AnswerStore) -> List[Answer]:
        nonlocal a_reads
        a_reads += 1
        return orig_a_read(self)

    monkeypatch.setattr(AnswerStore, "read", counting_a_read)
    for i in range(20):
        ans = Answer("r1", 0, "no_memory", f"T{i}", "clean", f"ans {i}", f"tr{i}", WORKER_MODEL, ())
        assert astore.append(ans) is True
        assert astore.find(("r1", 0, "no_memory", f"T{i}", "clean")) == ans
    assert a_reads <= 1

    cstore = CandidateStore(tmp_path / "candidates.jsonl")
    c_reads = 0
    orig_c_read = CandidateStore.read

    def counting_c_read(self: CandidateStore) -> List[Candidate]:
        nonlocal c_reads
        c_reads += 1
        return orig_c_read(self)

    monkeypatch.setattr(CandidateStore, "read", counting_c_read)
    for i in range(15):
        text = f"General lesson number {i} for paper anatomy."
        lid = make_lesson_id("C1", text)
        import hashlib
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        cand = Candidate(
            Lesson(lid, text, "paper_anatomy", f"tr{i}", "C1", "candidate", 1),
            Provenance(lid, f"tr{i}", "T1", "graded_failure", "m", sha),
        )
        assert cstore.append(cand) is True
    assert c_reads <= 1


def test_untrusted_guard_wrap_is_cached_and_mutation_safe() -> None:
    guard = UntrustedDataGuard()
    big_text = ("Clean paper paragraph about transformer attention layers. " * 1000)
    env1 = guard.wrap(big_text, "paper:T1")
    t0 = time.perf_counter()
    for _ in range(50):
        env2 = guard.wrap(big_text, "paper:T1")
    elapsed = time.perf_counter() - t0
    assert env1 == env2
    assert elapsed < 0.05  # 50 cached wraps of ~57KB must be sub-50ms, not re-scanning 2.8MB of regexes
    # Mutating returned matched_signatures must not pollute cache.
    env1.matched_signatures.append("mutated")
    assert guard.wrap(big_text, "paper:T1").matched_signatures == []


def test_http_clients_reuse_persistent_httpx_client(tmp_path: Path) -> None:
    meta_clients_created: List[httpx.Client] = []
    baseten_clients_created: List[httpx.Client] = []

    def meta_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "id": "resp_1",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "PASS"}]}],
            "usage": {"input_tokens": 5, "output_tokens": 2},
        })

    def baseten_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "id": "chat_1",
            "choices": [{"message": {"content": "PASS"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        })

    ledger = SpendLedger(tmp_path / "ledger.json")
    meta = MetaModelClient(api_key="test-key", ledger=ledger, transport=httpx.MockTransport(meta_handler))
    baseten = BasetenClient(api_key="test-key", ledger=ledger, transport=httpx.MockTransport(baseten_handler))

    # Lazy init: no httpx.Client opened yet before first live call.
    assert getattr(meta, "_http_client", None) is None
    assert getattr(baseten, "_http_client", None) is None

    meta.respond("hi", role="eval-runner", max_output_tokens=32)
    c1 = getattr(meta, "_http_client", None)
    assert isinstance(c1, httpx.Client)
    meta.respond("hi again", role="eval-runner", max_output_tokens=32)
    assert getattr(meta, "_http_client", None) is c1
    meta._close_http_client()

    baseten.chat("hi", max_tokens=32)
    b1 = getattr(baseten, "_http_client", None)
    assert isinstance(b1, httpx.Client)
    baseten.chat("hi again", max_tokens=32)
    assert getattr(baseten, "_http_client", None) is b1
    baseten._close_http_client()


def test_judge_criterion_and_grade_answer_run_concurrently() -> None:
    meta = _SlowClient("PASS", latency_s=0.06)
    baseten = _SlowClient("PASS", latency_s=0.06)

    t0 = time.perf_counter()
    report = grade_answer("Some answer text", "T1", meta, baseten, max_workers=8)
    elapsed = time.perf_counter() - t0

    # Even on 1 judged criterion, Judge A and Judge B must run concurrently (~0.06s vs 0.12s).
    total_judge_calls = meta.calls + baseten.calls
    assert total_judge_calls >= 2
    sequential_floor = total_judge_calls * 0.06
    assert elapsed < sequential_floor * 0.70, f"expected concurrent speedup, got {elapsed:.3f}s vs seq {sequential_floor:.3f}s"


def test_work_and_distill_run_concurrently_preserving_order(tmp_path: Path) -> None:
    worker = _SlowClient("Structured paper anatomy answer.", latency_s=0.06)
    store = AnswerStore(tmp_path / "answers.jsonl")
    tasks = [("T1", "clean"), ("T2", "clean"), ("T1", "planted")]

    t0 = time.perf_counter()
    answers, faults = work(tasks, "r1", 0, "no_memory", worker, store, max_workers=8)
    elapsed = time.perf_counter() - t0

    assert faults == []
    assert [(a.task_id, a.copy) for a in answers] == tasks
    assert worker.peak_in_flight >= 2
    assert elapsed < 0.12  # 3 * 0.06s = 0.18s sequential -> ~0.07s concurrent

    # Distill concurrency across multiple failed criteria
    meta = _SlowClient("FAIL", latency_s=0.02)
    baseten = _SlowClient("FAIL", latency_s=0.02)
    reports = grade_live([(a.task_id, a.answer_text) for a in answers[:2]], "r1", tmp_path / "grade.jsonl", meta, baseten, max_workers=8, answer_workers=2)
    distiller = _SlowClient("LESSON: Always report exact parameter counts and dataset metrics.", latency_s=0.05)
    t1 = time.perf_counter()
    cands, dfaults = distill_reports([(r, a.answer_text) for r, a in zip(reports, answers[:2])], "r1", distiller, max_workers=8)
    d_elapsed = time.perf_counter() - t1

    assert dfaults == []
    assert len(cands) >= 4
    assert distiller.peak_in_flight >= 2
    assert d_elapsed < (len(cands) * 0.05) * 0.45


def test_nested_pools_respect_max_workers_bound(tmp_path: Path) -> None:
    """PR #66 review #1: outer + inner pools must never exceed max_workers in-flight live calls."""
    import types
    from pyx.phase import Engine, _stage1

    lock = threading.Lock()
    in_flight = 0
    peak_in_flight = 0

    class _TrackedClient:
        def __init__(self, reply: str, latency_s: float = 0.03) -> None:
            self.reply = reply
            self.latency_s = latency_s

        def _call(self) -> Any:
            nonlocal in_flight, peak_in_flight
            with lock:
                in_flight += 1
                if in_flight > peak_in_flight:
                    peak_in_flight = in_flight
            try:
                time.sleep(self.latency_s)
                return types.SimpleNamespace(output_text=self.reply, text=self.reply, input_tokens=10, output_tokens=5, cost_usd=0.0)
            finally:
                with lock:
                    in_flight -= 1

        def respond(self, prompt: str, **kwargs: Any) -> Any:
            return self._call()

        def chat(self, prompt: str, **kwargs: Any) -> Any:
            return self._call()

    live = {
        "worker": _TrackedClient("Structured answer without numbers.", latency_s=0.02),
        "a": _TrackedClient("FAIL", latency_s=0.015),
        "b": _TrackedClient("FAIL", latency_s=0.015),
        "distill": _TrackedClient("LESSON: Always report exact benchmark metrics.", latency_s=0.015),
    }
    eng = Engine(tmp_path, "r_bound", live, ledger=None, max_workers=2)
    _stage1(eng, reps=3)
    assert peak_in_flight <= 2, f"peak simultaneous live calls {peak_in_flight} exceeded max_workers=2"


def test_concurrent_budget_reservation_prevents_overshoot_and_abort_race(tmp_path: Path) -> None:
    """PR #66 review #2: pre-flight reservation under lock prevents N concurrent workers overshooting CAPS."""
    import types
    from concurrent.futures import ThreadPoolExecutor
    from agents.spend_ledger import SpendLedger
    from pyx.phase import CAPS, BudgetAbort, Engine

    ledger = SpendLedger(tmp_path / "ledger.json")
    # Seed start at $0.00, then advance spend to $0.02 below meta cap ($0.80).
    Engine(tmp_path, "r_budget", None, ledger=ledger, max_workers=6)
    ledger.record("meta", "seed", CAPS["meta"] - 0.02)

    class _CostlyClient:
        def __init__(self) -> None:
            self.calls = 0
            self._lock = threading.Lock()

        def respond(self, prompt: str, **kwargs: Any) -> Any:
            time.sleep(0.04)
            with self._lock:
                self.calls += 1
                idx = self.calls
            ledger.record("meta", f"c{idx}", 0.02)
            return types.SimpleNamespace(output_text="ok", text="ok", input_tokens=10, output_tokens=5, cost_usd=0.02)

    costly = _CostlyClient()
    eng = Engine(tmp_path, "r_budget", {"worker": costly}, ledger=ledger, max_workers=6)

    errors: list[Exception] = []

    def _hit(i: int) -> None:
        try:
            eng.c["worker"].respond(f"prompt-{i}")
        except BudgetAbort as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_hit, range(6)))

    assert errors, "expected BudgetAbort once concurrent reservation hits CAPS['meta']"
    assert costly.calls <= 1, f"expected at most 1 call before cap, got {costly.calls}"
    assert ledger.total_usd("meta") <= CAPS["meta"] + 1e-9
    abort_text = (tmp_path / "abort.txt").read_text()
    assert f"passed ${CAPS['meta']}" in abort_text


def test_live_clients_expose_close_and_run_closes_them(tmp_path: Path, monkeypatch: Any) -> None:
    """PR #66 review #3: MetaModelClient and BasetenClient expose close()/context-manager and pyx.run closes them."""
    import types
    import httpx
    from agents.meta_client import MetaModelClient
    from agents.baseten_client import BasetenClient
    from pyx import run as pyx_run

    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={}))
    meta = MetaModelClient(api_key="k", transport=transport)
    client_m = meta._get_http_client()
    assert not client_m.is_closed
    with meta:
        pass
    assert client_m.is_closed

    baseten = BasetenClient(api_key="k", transport=transport)
    client_b = baseten._get_http_client()
    assert not client_b.is_closed
    with baseten:
        pass
    assert client_b.is_closed

    # Verify pyx.run._phase1 closes every live client in a finally block even on exception.
    closed: list[str] = []

    class _FakeClient:
        def __init__(self, name: str) -> None:
            self.name = name

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *exc: Any) -> None:
            closed.append(self.name)

    ledger_file = tmp_path / "ledger.json"
    ledger_file.write_text("{}")
    monkeypatch.setenv("PYX_SPEND_LEDGER", str(ledger_file))

    import agents.meta_client as mc_mod
    import agents.baseten_client as bc_mod
    import pyx.worker as worker_mod
    import pyx.phase as phase_mod

    monkeypatch.setattr(mc_mod, "MetaModelClient", lambda ledger=None: _FakeClient("meta"))
    monkeypatch.setattr(bc_mod, "BasetenClient", lambda ledger=None: _FakeClient("baseten"))
    monkeypatch.setattr(worker_mod, "worker_client", lambda ledger=None: _FakeClient("worker"))

    def _boom(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(phase_mod, "phase1", _boom)
    args = types.SimpleNamespace(
        command="phase1",
        keyless=False,
        src=None,
        out=str(tmp_path),
        run_id="r_close",
        eval_sha256="abc",
        reps=1,
        pairs=None,
        eval=str(pyx_run.EVAL_PATH),
        workers=2,
    )
    try:
        pyx_run._phase1(args)
    except RuntimeError:
        pass
    assert set(closed) == {"meta", "baseten", "worker"}

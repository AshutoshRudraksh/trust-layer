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

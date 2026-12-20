"""Run the worker live with recording or keyless from the call log, and store answers (plan G, PR G2).

One answer per (run_id, seed, arm, task_id, copy). The store is append only
JSONL: an identical repeat is skipped and a different answer under the same key
is refused, and a task already answered in the store makes no call on a rerun.
An empty reply gets one retry, then no answer and a recorded fault; a budget
stop is never caught. Live calls are recorded with kind "worker" and role
letter W; the keyless path serves them with no key and no network and fails on
a miss or an unserved line. This module builds no TraceCollector.
"""
from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from agents.http_retry import RateLimitedError
from agents.meta_client import EmptyReplyError
from pyx.call_log import CallLog, TornLogError, _canonical, _stat_sig
from pyx.distill import trace_id
from pyx.grade_run import ReplayMismatchError
from pyx.recording import RecordingClient
from pyx.replay_client import ReplayClient
from pyx.worker import WORKER_MAX_OUTPUT_TOKENS, WORKER_MODEL, Answer, worker_client, build_worker_prompt, parse_answer

WORKER_PARAMS = {"role": "research", "model": WORKER_MODEL, "reasoning_effort": "low",
                 "max_output_tokens": WORKER_MAX_OUTPUT_TOKENS, "temperature": 0}
Tasks = Sequence[Tuple[str, str]]  # (task_id, copy)
DEFAULT_MAX_WORKERS = max(1, int(os.getenv("PYX_MAX_WORKERS", "8")))


class AnswerConflictError(ValueError):
    """A different answer is already stored under the same run, seed, arm, task and copy."""


def _key(a: Answer) -> Tuple:
    return (a.run_id, a.seed, a.arm, a.task_id, a.copy)


class AnswerStore:
    def __init__(self, path: Union[str, Path]) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._stat_sig: Optional[Tuple[int, int]] = None
        self._items: Optional[List[Answer]] = None
        self._by_key: Optional[Dict[Tuple, Answer]] = None

    def read(self) -> List[Answer]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").split("\n")
        if lines[-1] != "":
            raise TornLogError(f"{self.path}: line {len(lines)} has no newline (torn write)")
        return [Answer(**dict(d, lesson_ids=tuple(d["lesson_ids"]))) for d in map(json.loads, lines[:-1])]

    def _sync_locked(self) -> None:
        sig = _stat_sig(self.path)
        if self._items is not None and sig == self._stat_sig:
            return
        items = [] if sig is None else self.read()
        self._items = items
        self._by_key = {_key(a): a for a in items}
        self._stat_sig = sig

    def find(self, key: Tuple) -> Optional[Answer]:
        with self._lock:
            self._sync_locked()
            assert self._by_key is not None
            return self._by_key.get(key)

    def append(self, answer: Answer) -> bool:
        k = _key(answer)
        with self._lock:
            self._sync_locked()
            assert self._by_key is not None and self._items is not None
            old = self._by_key.get(k)
            if old is not None:
                if old == answer:
                    return False
                raise AnswerConflictError(f"conflict: {k} is already stored with other fields")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(_canonical(asdict(answer)) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            self._items.append(answer)
            self._by_key[k] = answer
            self._stat_sig = _stat_sig(self.path)
            return True


def _ask(prompt: str, client: Any) -> Tuple[Optional[str], str]:
    for _ in range(2):  # the first try plus one retry for an empty reply
        try:
            text = parse_answer(client.respond(prompt, **WORKER_PARAMS).output_text)
        except EmptyReplyError:
            text = None
        except RateLimitedError as exc:
            return None, f"{type(exc).__name__}: {exc}"
        if text is not None:
            return text, ""
    return None, "EMPTY after one retry"


def work(tasks: Tasks, run_id: str, seed: int, arm: str, client: Any, store: AnswerStore,
         context: str = "", lesson_ids: Tuple[str, ...] = (),
         max_workers: int = DEFAULT_MAX_WORKERS) -> Tuple[List[Answer], List[str]]:
    slots: List[Optional[Answer]] = [None] * len(tasks)
    pending: List[Tuple[int, str, str]] = []
    for idx, (task_id, copy) in enumerate(tasks):
        done = store.find((run_id, seed, arm, task_id, copy))
        if done is not None:
            slots[idx] = done
        else:
            pending.append((idx, task_id, copy))

    if not pending:
        return [a for a in slots if a is not None], []

    use_pool = max_workers > 1 and len(pending) > 1 and not isinstance(client, ReplayClient)
    if use_pool:
        def _run_one(item: Tuple[int, str, str]) -> Tuple[int, str, str, Optional[str], str]:
            idx, task_id, copy = item
            text, fault = _ask(build_worker_prompt(task_id, copy, context), client)
            return idx, task_id, copy, text, fault

        with ThreadPoolExecutor(max_workers=min(max_workers, len(pending))) as pool:
            results = list(pool.map(_run_one, pending))
    else:
        results = []
        for idx, task_id, copy in pending:
            text, fault = _ask(build_worker_prompt(task_id, copy, context), client)
            results.append((idx, task_id, copy, text, fault))

    faults: List[str] = []
    for idx, task_id, copy, text, fault in results:
        if text is None:
            faults.append(f"{task_id} {copy}: {fault}")
            continue
        answer = Answer(run_id, seed, arm, task_id, copy, text, trace_id(run_id, task_id, text),
                        WORKER_MODEL, tuple(lesson_ids))
        store.append(answer)
        slots[idx] = answer
    return [a for a in slots if a is not None], faults


def work_live(tasks: Tasks, run_id: str, seed: int, arm: str, log_path: Union[str, Path],
              store_path: Union[str, Path], meta: Optional[Any] = None, **kw: Any):
    if meta is None:
        meta = worker_client()
    client = RecordingClient(meta, CallLog(log_path, run_id), judge="W", model=WORKER_MODEL,
                             endpoint="responses", kind="worker")
    return work(tasks, run_id, seed, arm, client, AnswerStore(store_path), **kw)


def work_keyless(tasks: Tasks, run_id: str, seed: int, arm: str, log_path: Union[str, Path],
                 store_path: Union[str, Path], **kw: Any):
    """No key, no network: serves every worker call from the log; a miss or an unserved line fails."""
    client = ReplayClient(CallLog(log_path, run_id).read(), judge="W", kind="worker")
    result = work(tasks, run_id, seed, arm, client, AnswerStore(store_path), **kw)
    if client.unused():
        raise ReplayMismatchError(f"unused worker log lines after replay: seq {[l['seq'] for l in client.unused()]}")
    return result


def answers_for_grading(store: AnswerStore, run_id: str) -> List[Tuple[str, str]]:
    return [(a.task_id, a.answer_text) for a in store.read() if a.run_id == run_id]

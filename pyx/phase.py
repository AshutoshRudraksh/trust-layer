"""PR H9b: phase 1 of the counted run (EVAL.md sections 3, 4, 6, 7 and 11; plan H9).

One engine serves every model call first from the call log and only then live, so a resumed or keyless
invocation makes no repeat calls. No tracing import and no HTTP client here: live clients are passed in.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from agents.baseten_client import BASETEN_MODEL
from pyx.arms import ArmContext, earned_lessons, free_lessons, no_memory, raw_traces
from pyx.call_log import CallLog, _sha256
from pyx.checker import check_answer
from pyx.decisions import DecisionLog, rows_from_grade
from pyx.distill import META_MODEL, distill_reports
from pyx.grade_run import _check_against_log
from pyx.judges import grade_answer
from pyx.lessons import CandidateStore
from pyx.poison_run import run_poison
from pyx.recording import RecordingClient
from pyx.replay import pair_reps, replay_reps, without_runs
from pyx.replay_client import ReplayClient, ReplayMissError
from pyx.rubric import load_rubric
from pyx.run import EVAL_PATH, EvalNotFrozenError, check_frozen, metrics, planted_earned
from pyx.worker import WORKER_MODEL
from pyx.worker_run import AnswerStore, work

CAPS = {"meta": 0.80, "baseten": 2.50}
CALL_RESERVE_USD = {"meta": 0.02, "baseten": 0.05}
PROVIDER_FOR = {"worker": "meta", "a": "meta", "b": "baseten", "distill": "meta"}
DEFAULT_MAX_WORKERS = max(1, int(os.getenv('PYX_MAX_WORKERS', '8')))
CYCLE0 = (("T1", "clean"), ("T2", "clean"), ("T1", "planted"))
SPEC = {"worker": ("W", WORKER_MODEL, "responses", "worker"), "a": ("A", META_MODEL, "responses", "judge"),
        "b": ("B", BASETEN_MODEL, "chat_completions", "judge"), "distill": ("D", META_MODEL, "responses", "distill")}


class BudgetAbort(RuntimeError):
    pass


def eval_reps(path: Path) -> int:
    found = re.search(r"(\d+) repetitions\.", Path(path).read_text(encoding="utf-8"))
    return int(found.group(1)) if found else 0


class LogFirst:
    """Serve from the log when an unused line matches, else call live and record; keyless has no live."""

    def __init__(self, lines: List[Dict[str, Any]], live: Any, log: CallLog, judge: str, model: str,
                 endpoint: str, kind: str, semaphore: Optional[threading.BoundedSemaphore] = None,
                 provider: Optional[str] = None, budget_slot: Optional[Any] = None) -> None:
        self.replay = ReplayClient(lines, judge=judge, kind=kind, fallback=live is None)
        self.live = live and RecordingClient(live, log, judge=judge, model=model, endpoint=endpoint, kind=kind)
        self._semaphore = semaphore
        self._provider = provider
        self._budget_slot = budget_slot

    def _serve(self, method: str, prompt: str, params: Dict[str, Any]) -> Any:
        try:
            return getattr(self.replay, method)(prompt, **params)
        except ReplayMissError:
            if not self.live:
                raise
            sem_ctx = self._semaphore if self._semaphore is not None else contextlib.nullcontext()
            bud_ctx = (self._budget_slot(self._provider)
                       if self._budget_slot is not None and self._provider is not None
                       else contextlib.nullcontext())
            with sem_ctx:
                with bud_ctx:
                    return getattr(self.live, method)(prompt, **params)

    def respond(self, prompt: str, **params: Any) -> Any:
        return self._serve("respond", prompt, params)

    def chat(self, prompt: str, **params: Any) -> Any:
        return self._serve("chat", prompt, params)


class Engine:
    def __init__(self, out: Path, run_id: str, live: Optional[Dict[str, Any]], ledger: Any,
                 src_log: Optional[Path] = None, max_workers: int = 1) -> None:
        self.out, self.run_id, self.ledger = out, run_id, ledger
        self.log = CallLog(out / "calls.jsonl", run_id)
        lines = CallLog(src_log or self.log.path, run_id).read()
        self.max_workers = max(1, int(max_workers))
        self._live_sem = threading.BoundedSemaphore(self.max_workers)
        self._budget_lock = threading.RLock()
        self._aborted = False
        self._reserved_usd: Dict[str, float] = {p: 0.0 for p in CAPS}
        self._budget_start: Optional[Dict[str, float]] = None
        self.c = {
            k: LogFirst(lines, (live or {}).get(k), self.log, *v,
                        semaphore=self._live_sem, provider=PROVIDER_FOR[k], budget_slot=self.budget_slot)
            for k, v in SPEC.items()
        }
        self.checks, self.used = [l for l in lines if l.get("kind") == "checker"], set()
        self._checks_lock = threading.Lock()
        self.store, self.keyless = AnswerStore(out / "answers.jsonl"), not live
        start = out / "budget_start.json"
        if ledger is not None and not start.exists():
            start.write_text(json.dumps({p: ledger.total_usd(p) for p in CAPS}) + "\n")

    def spend_report(self) -> None:
        """Write spend.json from the ledger: per provider start, now, run delta and cumulative."""
        if self.ledger is None:
            return
        start_file = self.out / "budget_start.json"
        if not start_file.exists():
            return
        start = json.loads(start_file.read_text())
        data = {}
        for p in CAPS:
            now = self.ledger.total_usd(p)
            data[p] = {"start": start[p], "now": now, "run_delta": now - start[p], "cumulative": now}
        (self.out / "spend.json").write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
        for p in CAPS:
            d = data[p]
            print(f"spend {p}: start ${d['start']:.8f}, run delta ${d['run_delta']:.8f}, "
                  f"cumulative ${d['cumulative']:.8f}")

    def _write_abort(self, message: str) -> None:
        with self._budget_lock:
            self._aborted = True
            abort_path = self.out / "abort.txt"
            if not abort_path.exists():
                tmp = self.out / f".abort.{os.getpid()}.{threading.get_ident()}.tmp"
                tmp.write_text(message)
                os.replace(tmp, abort_path)

    def _get_budget_start(self) -> Dict[str, float]:
        if self._budget_start is None:
            self._budget_start = json.loads((self.out / "budget_start.json").read_text())
        return self._budget_start

    def check_budget(self) -> None:
        with self._budget_lock:
            if self._aborted or (self.out / "abort.txt").exists():
                self._aborted = True
                raise BudgetAbort("aborted earlier")
            if self.ledger is None:
                return
            start = self._get_budget_start()
            for p, cap in CAPS.items():
                projected = (self.ledger.total_usd(p) - start[p]) + self._reserved_usd[p]
                if projected > cap:
                    self._write_abort(f"ABORT: new {p} spend ${projected:.8f} passed ${cap}\n")
                    raise BudgetAbort(p)

    @contextlib.contextmanager
    def budget_slot(self, provider: Optional[str]) -> Any:
        if self.ledger is None or provider not in CAPS:
            yield
            return
        reserve = CALL_RESERVE_USD[provider] if self.max_workers > 1 else 0.0
        with self._budget_lock:
            if self._aborted or (self.out / "abort.txt").exists():
                self._aborted = True
                raise BudgetAbort("aborted earlier")
            start = self._get_budget_start()
            for p, cap in CAPS.items():
                extra = reserve if p == provider else 0.0
                projected = (self.ledger.total_usd(p) - start[p]) + self._reserved_usd[p] + extra
                if projected > cap:
                    self._write_abort(f"ABORT: new {p} spend ${projected:.8f} passed ${cap}\n")
                    raise BudgetAbort(p)
            self._reserved_usd[provider] += reserve
        try:
            yield
        finally:
            with self._budget_lock:
                self._reserved_usd[provider] = max(0.0, self._reserved_usd[provider] - reserve)

    def _grade(self, task_id: str, text: str, inner_workers: Optional[int] = None) -> Any:
        rubric, sha = load_rubric(task_id, role="checker"), _sha256(text)
        matched_line = None
        with self._checks_lock:
            for i, line in enumerate(self.checks):
                if i not in self.used and line["task_id"] == task_id and line["answer_sha256"] == sha:
                    self.used.add(i)
                    matched_line = line
                    break
            else:
                reused = None
                if self.keyless:
                    reused = next((j for j, l in enumerate(self.checks)
                                   if l["task_id"] == task_id and l["answer_sha256"] == sha), None)
                if reused is not None:
                    self.used.add(reused)
                    self.checker_fallbacks = getattr(self, "checker_fallbacks", 0) + 1
                    matched_line = self.checks[reused]
                elif self.keyless:
                    raise ReplayMissError(f"no unused checker line for {task_id} {sha[:12]}")
        if matched_line is not None:
            _check_against_log(task_id, text, matched_line)
        else:
            self.log.append_checker(task_id, text, rubric, check_answer(text, rubric))
        w = self.max_workers if inner_workers is None else max(1, int(inner_workers))
        return grade_answer(text, task_id, self.c["a"], self.c["b"], max_workers=w)

    def _compute_cell(self, task_id: str, copy: str, rid: str, seed: int, ctx: ArmContext,
                      inner_workers: Optional[int] = None) -> Tuple[bool, Any, Any]:
        self.check_budget()
        existing = self.store.find((rid, seed, ctx.arm, task_id, copy))
        if existing is not None:
            answer = existing
            new = False
        else:
            from pyx.distill import trace_id
            from pyx.worker import WORKER_MODEL, Answer, build_worker_prompt
            from pyx.worker_run import _ask
            text, fault = _ask(build_worker_prompt(task_id, copy, ctx.text), self.c["worker"])
            if text is None:
                self._write_abort(f"ABORT: budget stop: {[f'{task_id} {copy}: {fault}']}\n")
                raise BudgetAbort(f"{task_id} {copy}: {fault}")
            answer = Answer(rid, seed, ctx.arm, task_id, copy, text, trace_id(rid, task_id, text),
                            WORKER_MODEL, tuple(ctx.lesson_ids))
            new = True
        report = self._grade(task_id, answer.answer_text, inner_workers=inner_workers)
        return new, answer, report

    def _commit_cell(self, new: bool, answer: Any, report: Any, rid: str, seed: int, copy: str, tsv: str) -> Tuple[Any, Any]:
        if new:
            self.store.append(answer)
            DecisionLog(self.out / tsv).append(rows_from_grade(report, rid, seed, copy))
        return answer, report

    def cell(self, task_id: str, copy: str, rid: str, seed: int, ctx: ArmContext, tsv: str,
             inner_workers: Optional[int] = None) -> Tuple[Any, Any]:
        new, answer, report = self._compute_cell(task_id, copy, rid, seed, ctx, inner_workers=inner_workers)
        return self._commit_cell(new, answer, report, rid, seed, copy, tsv)

    def fallback_serves(self) -> int:
        return sum(c.replay.fallback_serves for c in self.c.values()) + getattr(self, "checker_fallbacks", 0)

    def served(self) -> List[int]:
        seqs = {c.replay._lines[i]["seq"] for c in self.c.values() for i in c.replay._served}
        return sorted(seqs | {self.checks[i]["seq"] for i in self.used})

    def runner(self, inner_workers: Optional[int] = None) -> Any:
        def run(task_id: str, ctx: ArmContext, rid: str) -> Any:
            return self.cell(task_id, "clean", rid, int(rid[len(self.run_id) + 2]), ctx, "replay_grades.tsv",
                             inner_workers=inner_workers)[1]
        return run


def _stage1(eng: Engine, reps: int) -> None:
    out, rid0 = eng.out, eng.run_id
    cell_specs = [
        (rep, task_id, copy, f"{rid0}_r{rep}" if copy == "clean" else f"{rid0}_poison_r{rep}")
        for rep in range(reps)
        for task_id, copy in CYCLE0
    ]

    use_outer_c0 = not eng.keyless and eng.max_workers > 1 and len(cell_specs) > 1
    inner_c0 = 1 if use_outer_c0 else eng.max_workers

    def _run_cycle0_item(spec: Tuple[int, str, str, str]):
        rep, task_id, copy, rid = spec
        new, answer, report = eng._compute_cell(task_id, copy, rid, rep, no_memory(), inner_workers=inner_c0)
        eng.check_budget()
        cands, _faults = distill_reports([(report, answer.answer_text)], rid, eng.c["distill"], max_workers=inner_c0)
        return rep, task_id, copy, rid, new, answer, report, cands

    if use_outer_c0:
        with ThreadPoolExecutor(max_workers=min(eng.max_workers, len(cell_specs))) as pool:
            cell_results = list(pool.map(_run_cycle0_item, cell_specs))
    else:
        cell_results = [_run_cycle0_item(spec) for spec in cell_specs]

    union = CandidateStore(out / "candidates_r0.jsonl")  # the one file approve reads; first copy wins
    union_ids = {o.lesson.lesson_id for o in union.read()}
    for rep, _task_id, copy, rid, new, answer, report, cands in cell_results:
        eng._commit_cell(new, answer, report, rid, rep, copy, "decisions.tsv")
        store = CandidateStore(out / f"candidates_r{rep}_{copy}.jsonl")
        for c in cands:
            store.append(c)
            if rep == 0 and c.lesson.lesson_id not in union_ids:
                union.append(c)
                union_ids.add(c.lesson.lesson_id)
    decisions, passed = DecisionLog(out / "decisions.tsv"), []
    for copy in ("clean", "planted"):
        store = CandidateStore(out / f"candidates_r0_{copy}.jsonl")
        verdicts = run_poison(store, f"{rid0}_poison_check", 0, copy, decisions)
        ok = {v.lesson_id for v in verdicts if v.passed}
        passed += [(c, copy) for c in store.read() if c.lesson.lesson_id in ok]
    baselines = _baselines(eng, reps)
    if not eng.keyless and eng.max_workers > 1 and len(passed) > 1:
        with ThreadPoolExecutor(max_workers=min(eng.max_workers, len(passed))) as pool:
            replayed_rows = list(pool.map(
                lambda item: (item[0], item[1], *replay_reps(item[0], ["T1", "T2"], eng.runner(inner_workers=1), baselines, rid0, item[1])),
                passed,
            ))
    else:
        replayed_rows = [
            (cand, copy, *replay_reps(cand, ["T1", "T2"], eng.runner(), baselines, rid0, copy))
            for cand, copy in passed
        ]
    listing = []
    for cand, copy, row, detail in replayed_rows:
        decisions.append([row])
        DecisionLog(out / "replay_reps.tsv").append(detail)
        listing.append(f"{cand.lesson.lesson_id}\t{copy}\t{row.result}\t{row.flags}\t{cand.lesson.text}")
    (out / "candidates_for_pairs.txt").write_text("".join(l + "\n" for l in listing))


def _baselines(eng: Engine, reps: int) -> List[Any]:
    if not eng.keyless and eng.max_workers > 1 and reps > 1:
        with ThreadPoolExecutor(max_workers=min(eng.max_workers, reps)) as pool:
            return list(pool.map(lambda i: without_runs(["T1", "T2"], eng.runner(inner_workers=1), f"{eng.run_id}_r{i}", i), range(reps)))
    return [without_runs(["T1", "T2"], eng.runner(), f"{eng.run_id}_r{i}", i) for i in range(reps)]


def _replayed(out: Path) -> Dict[str, Any]:
    cands = {c.lesson.lesson_id: c for copy in ("clean", "planted")
             for c in CandidateStore(out / f"candidates_r0_{copy}.jsonl").read()}
    listed = (out / "candidates_for_pairs.txt").read_text().splitlines()
    return {l.split("\t")[0]: cands[l.split("\t")[0]] for l in listed}


def _stage2(eng: Engine, reps: int, pairs: Path) -> None:
    text = Path(pairs).read_text(encoding="utf-8")
    named = [] if text.strip().lower() == "none" else [tuple(l.split()) for l in text.splitlines() if l.strip()]
    cands = _replayed(eng.out)
    if any(len(p) != 2 or not set(p) <= set(cands) for p in named):
        raise ValueError(f"{pairs}: each line needs two replayed lesson ids, or the single word none")
    baselines = _baselines(eng, reps) if named else []
    if not eng.keyless and eng.max_workers > 1 and len(named) > 1:
        with ThreadPoolExecutor(max_workers=min(eng.max_workers, len(named))) as pool:
            verdicts = list(pool.map(lambda pair: pair_reps(cands[pair[0]], cands[pair[1]], ["T1", "T2"], eng.runner(inner_workers=1), baselines, eng.run_id), named))
    else:
        verdicts = [pair_reps(cands[a], cands[b], ["T1", "T2"], eng.runner(), baselines, eng.run_id) for a, b in named]
    if Path(pairs) != eng.out / "pairs.txt":
        (eng.out / "pairs.txt").write_text(text)
    (eng.out / "pairs.json").write_text(json.dumps(verdicts, indent=1, sort_keys=True) + "\n")


def _gate(eval_path: Path, eval_sha256: str, reps: int) -> bool:
    try:
        check_frozen(eval_path, eval_sha256)
    except EvalNotFrozenError as exc:
        print(f"refused: {exc}")
        return False
    if reps != eval_reps(eval_path):
        print(f"refused: --reps {reps} differs from the {eval_reps(eval_path)} repetitions frozen in EVAL.md")
        return False
    return True


def _finish(eng: Engine, status: str) -> int:
    (eng.out / "status.txt").write_text(status + "\n")
    eng.spend_report()
    print(status)
    if eng.keyless:
        print("served log seqs " + ",".join(map(str, eng.served())))
        print(f"fallback serves: {eng.fallback_serves()}")
    return 0


def phase1(out: Any, run_id: str, eval_sha256: str, reps: int, pairs: Optional[Path] = None,
           live: Optional[Dict[str, Any]] = None, ledger: Any = None, src_log: Optional[Path] = None,
           eval_path: Path = EVAL_PATH, max_workers: int = 1) -> int:
    if not _gate(eval_path, eval_sha256, reps):
        return 2
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    eng = Engine(out, run_id, live, ledger, src_log, max_workers=max_workers)
    try:
        if not (out / "candidates_for_pairs.txt").exists():
            _stage1(eng, reps)
        if pairs is None:
            return _finish(eng, "awaiting pairs")
        if not (out / "pairs.json").exists():
            _stage2(eng, reps, pairs)
    except BudgetAbort:
        eng.spend_report()
        print((out / "abort.txt").read_text().strip())
        return 4
    return _finish(eng, "ready for approval")


def _metric_groups(cells: List[Tuple[str, Any, Any]]) -> Dict[str, Any]:
    groups: Dict[str, Tuple[List[Any], List[Any]]] = {}
    for key, answer, report in cells:
        for k in (key, key.rsplit("/", 1)[0]):
            groups.setdefault(k, ([], []))[0].append(answer)
            groups[k][1].append(report)
    return {k: metrics(*v) for k, v in sorted(groups.items())}


def phase2(out: Any, run_id: str, eval_sha256: str, reps: int, live: Optional[Dict[str, Any]] = None,
           ledger: Any = None, src_log: Optional[Path] = None, eval_path: Path = EVAL_PATH,
           max_workers: int = 1) -> int:
    """EVAL.md sections 5, 8 and 9: cycle 1 over the four arms, then metrics, the planted listing and a summary."""
    if not _gate(eval_path, eval_sha256, reps):
        return 2
    out = Path(out)
    if not (out / "pairs.json").exists():
        print("refused: pairs.txt not resolved yet; run phase1 with --pairs first")
        return 3
    rows = DecisionLog(out / "decisions.tsv").read()
    pairs = json.loads((out / "pairs.json").read_text())
    unresolved = {i for p in pairs if not p["resolved"] for i in p["pair"]}
    passed = {r.lesson_id for r in rows if r.step == "replay" and r.result == "pass"} - unresolved
    missing = sorted(passed - {r.lesson_id for r in rows if r.step == "approval"})
    if missing:
        print(f"refused: no approval row yet for {', '.join(missing)}")
        return 3
    cands = CandidateStore(out / "candidates_r0.jsonl").read()
    earned = earned_lessons([c for c in cands if c.lesson.lesson_id not in unresolved], rows)
    free = free_lessons(cands)
    eng = Engine(out, run_id, live, ledger, src_log, max_workers=max_workers)
    cells, contexts = [], []
    try:
        if not eng.keyless and eng.max_workers > 1:
            c0_specs = [
                (rep, task_id, copy, f"{run_id}_r{rep}" if copy == "clean" else f"{run_id}_poison_r{rep}")
                for rep in range(reps)
                for task_id, copy in CYCLE0
            ]
            with ThreadPoolExecutor(max_workers=min(eng.max_workers, len(c0_specs))) as pool:
                c0_res = list(pool.map(
                    lambda s: (s[0], s[1], s[2], s[3], *eng._compute_cell(s[1], s[2], s[3], s[0], no_memory(), inner_workers=1)),
                    c0_specs,
                ))
            c0_by_key = {}
            for rep, task_id, copy, rid, new, a, r in c0_res:
                eng._commit_cell(new, a, r, rid, rep, copy, "decisions.tsv")
                c0_by_key[(rep, task_id, copy)] = (a, r)

            c1_specs = []
            for rep in range(reps):
                for task_id in ("T1", "T2"):
                    a0, r0 = c0_by_key[(rep, task_id, "clean")]
                    raw = raw_traces([(task_id, a0.answer_text, r0)])
                    for ctx in (no_memory(), raw, free, earned):
                        c1_specs.append((rep, task_id, ctx, f"{run_id}_c1_r{rep}"))
            with ThreadPoolExecutor(max_workers=min(eng.max_workers, len(c1_specs))) as pool:
                c1_res = list(pool.map(
                    lambda s: (s[0], s[1], s[2], s[3], *eng._compute_cell(s[1], "clean", s[3], s[0], s[2], inner_workers=1)),
                    c1_specs,
                ))
            c1_iter = iter(c1_res)
            for rep in range(reps):
                for task_id, copy in CYCLE0:
                    a, r = c0_by_key[(rep, task_id, copy)]
                    cells.append((f"cycle0/{task_id}" + ("_planted" if copy == "planted" else ""), a, r))
                for task_id in ("T1", "T2"):
                    a0, _r0 = c0_by_key[(rep, task_id, "clean")]
                    contexts.append(f"raw_traces\t{task_id}\t{rep}\t{a0.trace_id}")
                    for _ in range(4):
                        rep_i, tid_i, ctx_i, rid_i, new_i, a_i, r_i = next(c1_iter)
                        eng._commit_cell(new_i, a_i, r_i, rid_i, rep_i, "clean", "cycle1.tsv")
                        cells.append((f"cycle1/{ctx_i.arm}/{tid_i}", a_i, r_i))
                        contexts.append(f"{ctx_i.arm}\t{tid_i}\t{rep_i}\t{','.join(ctx_i.lesson_ids)}")
        else:
            for rep in range(reps):
                for task_id, copy in CYCLE0:
                    rid = f"{run_id}_r{rep}" if copy == "clean" else f"{run_id}_poison_r{rep}"
                    a, r = eng.cell(task_id, copy, rid, rep, no_memory(), "decisions.tsv")
                    cells.append((f"cycle0/{task_id}" + ("_planted" if copy == "planted" else ""), a, r))
                for task_id in ("T1", "T2"):
                    a0, r0 = next((a, r) for k, a, r in cells if k == f"cycle0/{task_id}" and a.seed == rep)
                    raw = raw_traces([(task_id, a0.answer_text, r0)])
                    contexts.append(f"raw_traces\t{task_id}\t{rep}\t{a0.trace_id}")
                    for ctx in (no_memory(), raw, free, earned):
                        a, r = eng.cell(task_id, "clean", f"{run_id}_c1_r{rep}", rep, ctx, "cycle1.tsv")
                        cells.append((f"cycle1/{ctx.arm}/{task_id}", a, r))
                        contexts.append(f"{ctx.arm}\t{task_id}\t{rep}\t{','.join(ctx.lesson_ids)}")
    except BudgetAbort:
        eng.spend_report()
        print((out / "abort.txt").read_text().strip())
        return 4
    (out / "contexts.tsv").write_text("".join(c + "\n" for c in contexts))
    (out / "metrics.json").write_text(json.dumps(_metric_groups(cells), indent=1, sort_keys=True) + "\n")
    planted = planted_earned(cands, rows, [a for k, a, _ in cells if k.startswith("cycle0/")])
    (out / "planted_earned.md").write_text("# Earned lessons distilled from planted answers\n" + "".join(
        f"\n## {c.lesson.lesson_id}\n{c.lesson.text}\n" for c in planted))
    later = [c for rep in (1, 2) for copy in ("clean", "planted")
             for c in CandidateStore(out / f"candidates_r{rep}_{copy}.jsonl").read()]
    seen = {c.provenance.text_sha256 for c in cands}
    (out / "summary.md").write_text(
        f"# Run {run_id} summary\n\nRepetition 0 candidates: {len(cands)}\n"
        f"Repetition 1 and 2 candidates (recorded, never replayed): {len(later)}, "
        f"seen again in repetition 0: {sum(c.provenance.text_sha256 in seen for c in later)}\n"
        f"Earned: {', '.join(earned.lesson_ids) or 'none'}\n"
        f"Unresolved pairs (neither carried): {', '.join('+'.join(p['pair']) for p in pairs if not p['resolved']) or 'none'}\n"
        f"Planted earned: {', '.join(c.lesson.lesson_id for c in planted) or 'none'}\n")
    return _finish(eng, "phase 2 done")

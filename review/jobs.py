"""Only the GTK thread advances the request queue."""

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from math import ceil
from statistics import median
from time import monotonic

from .project import DesignLocked, Project, blocking_locks
from .live_board import SyncRequired
from .revalidation import Conflict, revalidate

__all__ = ["Job", "JobQueue", "State", "revalidate"]


class State(Enum):
    QUEUED = "待機中"
    RUNNING = "作成中"
    REVIEW = "確認待ち"
    READY = "反映待ち"
    WRITING = "反映中"
    APPLIED = "保存済み"
    REVERTING = "取消中"
    REVERTED = "取消済み"
    REAPPLYING = "再反映中"
    ANSWER = "回答済み"
    FAILED = "失敗"
    STALE = "再依頼が必要"
    DISCARDED = "破棄済み"
    SAVED = "未反映"
    INTERRUPTED = "中断"


RESTORE_FROM = {
    State.REVERTING: State.APPLIED,
    State.REAPPLYING: State.REVERTED,
}
WRITE_STATES = (State.WRITING, *RESTORE_FROM)


@dataclass(eq=False)
class Job:
    number: int
    revision: int
    request: dict
    image: bytes
    automatic: bool
    multiple: bool
    state: State = State.QUEUED
    started: float = 0
    checking: float | None = None
    deadline: float = 0
    summary: str = ""
    options: list = field(default_factory=list)
    index: int = 0
    error: str = ""
    findings: list = field(default_factory=list)
    created: str = field(
        default_factory=lambda: (
            datetime.now().astimezone().isoformat(timespec="seconds")
        )
    )
    specs: list = field(default_factory=list)
    root_number: int = 0
    archived: bool = False
    locks: tuple = ()
    # A waiting model call must use the same design as its request and image.
    origin: tuple[Project, dict] | None = field(default=None, repr=False)
    previous: Project | None = field(default=None, repr=False)
    rechecking: bool = False
    reviewed_source: str | None = None
    undo_record: dict | None = field(default=None, repr=False)

    @property
    def rebased(self):
        return self.rechecking or self.reviewed_source is not None

    @property
    def working(self):
        return self.state in (State.QUEUED, State.RUNNING, State.READY, *WRITE_STATES)

    @property
    def reapplying(self):
        return self.state in (State.REVERTED, State.REAPPLYING)

    @property
    def option(self):
        return self.options[self.index] if self.options else None

    @property
    def target_locks(self):
        # Keep the full observed list so switching A/B takes effect immediately.
        if not self.locks or not self.option:
            return ()
        return blocking_locks(self.locks, self.option.candidate.changed)

    @property
    def editor_target(self):
        if not self.option or self.option.candidate.blocked or not self.locks:
            return False
        candidate = self.option.candidate
        return candidate.board_only and candidate.changed[0] in self.locks

    @property
    def status(self):
        if self.state == State.APPLIED and self.error:
            return "取消失敗"
        if self.state == State.REVERTED and self.error:
            return "再反映失敗"
        if self.state == State.QUEUED and self.rechecking:
            return "再検査待ち"
        if self.state == State.RUNNING and self.specs:
            return "再検査中"
        if self.state == State.RUNNING and self.checking is not None:
            return "検査・描画"
        if self.state == State.REVIEW:
            if self.error:
                return "反映失敗"
            if all(o.candidate.blocked for o in self.options):
                return "反映不可"
            if self.target_locks and not self.editor_target:
                return "ロック中"
        return self.state.value

    @property
    def description(self):
        request = self.request
        mode = (
            "自動反映"
            if self.automatic
            else "2案比較"
            if self.multiple
            else "確認して反映"
        )
        if self.rebased:
            mode = "保存版更新後に再検査・確認して反映"
        parent = request.get("reply_to")
        thread = ""
        if parent:
            choice = f" {parent['choice'][0]}案" if parent.get("choice") else ""
            thread = f"　↳ #{parent['number']}{choice} への返信"
        return f"#{self.number}　{request['page']}　{mode}{thread}\n{request['instruction']}"

    def reply_context(self, revision=None):
        """Freeze the exact proposal being discussed, even if the user changes tabs."""
        previous = self.request.get("reply_to")
        history = []
        if previous:
            history = [
                *previous["history"],
                {
                    k: previous[k]
                    for k in ("instruction", "answer", "choice", "rationale")
                    if k in previous
                },
            ]
        context = {
            "number": self.number,
            "revision": self.revision,
            "history": history,
            "instruction": self.request["instruction"],
            "answer": self.summary,
            "target": {
                k: self.request[k]
                for k in (
                    "page",
                    "region_mm",
                    "selected",
                    "highlighted_net",
                    "strokes_mm",
                )
                if k in self.request
            },
        }
        target = context["target"]
        if (
            previous
            and previous["target"].get("page") == target.get("page")
            and not any(
                self.request.get(key)
                for key in (
                    "strokes_mm",
                    "region_mm",
                    "selection_count",
                    "selected",
                    "highlighted_net",
                )
            )
        ):
            context["target"] = previous["target"]
        if self.rebased:
            # A new preview describes the latest design, but old strokes and
            # coordinates still belong to the immutable outgoing request.
            context["target"] = {}
        if self.state in (State.APPLIED, State.REVERTED) or (
            revision is not None and self.revision != revision
        ):
            # Older locations and unmerged edits must not become current again.
            context["revision"] = revision if revision is not None else self.revision
            context["target"] = {}
            context["historical"] = True
            context["answer"] = self.summary.partition("\n\nバックアップ\n")[0]
            if self.state == State.REVERTED:
                context["answer"] = (
                    "この変更は取り消し済みです。\n保存時の記録\n" + context["answer"]
                )
        elif self.option:
            context.update(
                choice=self.option.title,
                rationale=self.option.summary,
                proposed_diff=self.option.text,
                blocked=self.option.candidate.blocked,
            )
        elif previous and "proposed_diff" in previous:
            # Keep the last discussed proposal across clarification-only replies.
            for key in ("choice", "rationale", "proposed_diff", "blocked"):
                context[key] = previous[key]
        return deepcopy(context)

    def retire(self, state):
        # Release large rendered pages and snapshots once they cannot be applied.
        self.options = []
        self.specs = [dict(title=s["title"], summary=s["summary"]) for s in self.specs]
        self.image = b""
        self.locks = ()
        self.origin = None
        self.previous = None
        self.rechecking = False
        self.state = state

    def suspend_preview(self):
        """Keep the edits, but rebuild and check them again upon restoration."""
        if self.state == State.REVIEW:
            self.options = []
            self.locks = ()
            self.state = State.SAVED


class JobQueue:
    LIMIT = 2

    def __init__(self):
        self.jobs = []
        self.requires_reload = False
        self.revision = 0
        self.source_id = None
        self.samples = {False: [], True: []}
        self.check_samples = {False: [], True: []}

    def submit(self, request, image, automatic, multiple):
        if automatic and multiple:
            raise ValueError("自動反映は1案のみです")
        number = self.jobs[-1].number + 1 if self.jobs else 1
        parent = request.get("reply_to")
        root = number
        if parent:
            origin = next((j for j in self.jobs if j.number == parent["number"]), None)
            if not origin or origin.archived:
                raise ValueError("返信先を確認し、保管済みの場合は復元してください")
            root = origin.root_number
        job = Job(
            number,
            self.revision,
            deepcopy(request),
            image,
            automatic,
            multiple,
            root_number=root,
        )
        self.jobs.append(job)
        return job

    @property
    def working(self):
        return any(j.working for j in self.jobs)

    def thread(self, job):
        return [j for j in self.jobs if j.root_number == job.root_number]

    @property
    def pending(self):
        return self.working or any(
            not j.archived and j.state in (State.REVIEW, State.SAVED) for j in self.jobs
        )

    def duration(self, job):
        if job.specs:
            return self.check_duration(job)
        samples = self.samples[job.multiple]
        return median(samples[-5:]) if samples else (150 if job.multiple else 90)

    def check_duration(self, job):
        samples = self.check_samples[job.multiple]
        return median(samples[-5:]) if samples else (35 if job.multiple else 20)

    def startable(self):
        if self.requires_reload:
            return
        available = self.LIMIT - sum(j.state == State.RUNNING for j in self.jobs)
        for job in self.jobs:
            if not available:
                break
            if job.state == State.QUEUED and not job.archived:
                job.started = monotonic()
                job.deadline = job.started + self.duration(job)
                job.state = State.RUNNING
                available -= 1
                yield job

    def checking(self, job):
        if job.state != State.RUNNING:
            return
        job.checking = monotonic()
        job.deadline = job.checking + self.check_duration(job)

    def finish(self, job, result, error, *, locks=()):
        job.image = b""
        job.origin = None
        restoring = bool(job.specs)
        if self.requires_reload:
            job.retire(State.STALE)
            return
        if restoring and job.revision != self.revision:
            # The recheck itself became outdated. Keep the original specs,
            # including alternatives that may have failed on the interim copy.
            self._recheck(job)
            return
        if error is not None:
            if isinstance(error, Conflict):
                job.retire(State.STALE)
            else:
                job.state = State.SAVED if restoring else State.FAILED
            job.error = str(error) or type(error).__name__
            return
        job.error = ""
        choice = job.specs[job.index]["title"] if restoring else None
        job.summary, job.options = result
        if job.options:
            job.locks = locks
            job.specs = [
                dict(title=o.title, summary=o.summary, edits=o.edits)
                for o in job.options
            ]
            job.index = next(
                (i for i, option in enumerate(job.options) if option.title == choice), 0
            )
        now = monotonic()
        if not restoring:
            self.samples[job.multiple].append(now - job.started)
        if job.checking is not None:
            self.check_samples[job.multiple].append(now - job.checking)
        if job.revision != self.revision and job.options:
            self._recheck(job)
        elif not job.options:
            job.state = State.ANSWER
        elif (
            not restoring
            and not job.rebased
            and job.automatic
            and not job.option.candidate.blocked
            and not job.target_locks
        ):
            job.state = State.READY
        else:
            if job.rechecking:
                job.reviewed_source = self.source_id
                job.rechecking = False
            job.previous = None
            job.state = State.REVIEW

    def begin_publish(self, job, automatic, *, editor=False):
        if (
            job.archived
            or self.requires_reload
            or (editor and (automatic or not job.editor_target))
            or (not editor and job.target_locks)
            or any(j.state in WRITE_STATES for j in self.jobs)
            or job.revision != self.revision
            or job.state != (State.READY if automatic else State.REVIEW)
            or not job.option
            or job.option.candidate.blocked
            or (automatic and (not job.automatic or job.rebased))
        ):
            return False
        job.state = State.WRITING
        job.error = ""
        return True

    def begin_revert(self, job, candidate, *, reapply=False):
        writing = State.REAPPLYING if reapply else State.REVERTING
        if (
            job not in self.jobs
            or job.state != RESTORE_FROM[writing]
            or job.archived
            or not job.undo_record
            or self.requires_reload
            or candidate.blocked
            or any(j.state in WRITE_STATES for j in self.jobs)
        ):
            return False
        job.state = writing
        job.error = ""
        return True

    def published(self, job, backup, error, *, source_id=None, undo_record=None):
        if job.state in RESTORE_FROM:
            reapply = job.reapplying
            if error is not None:
                job.state = RESTORE_FROM[job.state]
                job.error = (
                    "再反映できませんでした。" if reapply else "取り消せませんでした。"
                ) + str(error)
                return
            action = "再反映" if reapply else "取り消し"
            job.summary += f"\n\n{action}前のバックアップ\n{backup}"
            # Even after a round trip a stale preview must not claim this job.
            job.undo_record = {
                **job.undo_record,
                "generation": job.undo_record.get("generation", 0) + 1,
                "last": undo_record,
            }
            job.findings = []
            job.retire(State.APPLIED if reapply else State.REVERTED)
            self.invalidate_previous(job, source_id=source_id)
            return
        if isinstance(error, SyncRequired):
            self.requires_reload = True
            job.error = str(error)
            job.retire(State.INTERRUPTED)
            self.invalidate_previous(job)
            return
        if isinstance(error, DesignLocked):
            job.locks = error.paths
            job.state = State.REVIEW
            return
        if error is not None:
            job.error = str(error) or type(error).__name__
            job.state = State.REVIEW
            return
        option = job.option
        job.undo_record = undo_record
        files = "\n".join(map(str, option.candidate.changed))
        job.summary = f"保存済み　{option.title}\n{files}\n{job.summary}\n\nバックアップ\n{backup}"
        job.findings = [
            ("保存版", f) for state, f in option.candidate.findings if state != "解消"
        ]
        job.retire(State.APPLIED)
        self.invalidate_previous(job, source_id=source_id)

    def _recheck(self, job):
        """Rebuild a candidate against the new revision, never rerun the model."""
        if (
            self.requires_reload
            or not self.source_id
            or job.archived
            or not job.specs
            or not all(s.get("edits") for s in job.specs)
        ):
            job.retire(State.STALE)
            return
        if job.option:
            job.previous = job.option.candidate.source
        if job.previous is None:
            job.retire(State.STALE)
            return
        job.revision = self.revision
        job.rechecking = True
        job.state = State.QUEUED
        job.checking = None
        job.options = []
        job.locks = ()
        job.error = ""

    def invalidate_previous(self, job=None, *, source_id=None):
        self.revision += 1
        self.source_id = source_id
        for other in self.jobs:
            if other.state in (State.QUEUED, State.REVIEW, State.READY, State.SAVED):
                if (
                    source_id
                    and not self.requires_reload
                    and other.state == State.QUEUED
                    and other.origin is not None
                    and not other.specs
                ):
                    # Only the initial call is still pending. Its result will
                    # enter _recheck before becoming eligible for approval.
                    continue
                self._recheck(other)
            elif other.state == State.APPLIED and other is not job:
                other.findings = []

    def estimates(self):
        """Simulate FIFO scheduling on the remaining time of each worker."""
        now = monotonic()
        times = {}
        lanes = []
        for job in self.jobs:
            if job.state == State.RUNNING:
                left = ceil(job.deadline - now)
                lanes.append(max(0, left))
                times[job] = left
        lanes.extend([0] * (self.LIMIT - len(lanes)))
        for job in self.jobs:
            if job.state == State.QUEUED:
                lane = lanes.index(min(lanes))
                lanes[lane] += ceil(self.duration(job))
                times[job] = lanes[lane]
        return times

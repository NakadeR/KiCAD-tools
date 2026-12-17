"""Private, project-scoped storage. Never deserialize executable objects."""

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from .jobs import RESTORE_FROM, WRITE_STATES, Job, JobQueue, State


def fingerprint(project):
    digest = hashlib.sha256()
    for path, content in sorted(project.files.items()):
        digest.update(os.fsencode(path) + b"\0")
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def add_member(db, request, number=None):
    """Allocate stable numbers, or index existing requests in their original order."""
    root = None
    if reply := request.get("reply_to"):
        parent = db.execute(
            "SELECT root FROM members WHERE number=? AND archived=0",
            (reply["number"],),
        ).fetchone()
        if not parent:
            raise sqlite3.IntegrityError("返信先が見つかりません。再読込してください")
        root = parent["root"]
    owner = os.getpid() if number is None else None
    number = db.execute(
        "INSERT INTO members(number, root, owner) VALUES(?, ?, ?)",
        (number, root, owner),
    ).lastrowid
    if root is None:
        root = number
        db.execute("UPDATE members SET root=number WHERE number=?", (number,))
    return number, root


def save_session(db, session):
    # An older window may be holding a reply to a removed thread.
    reply = session.get("reply_to")
    if (
        reply
        and not db.execute(
            "SELECT 1 FROM members WHERE number=? AND archived=0", (reply["number"],)
        ).fetchone()
    ):
        session = {**session, "reply_to": None}
    db.execute("INSERT OR REPLACE INTO session VALUES(1, ?)", (encode(session),))


class History:
    def __init__(self, project):
        root = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
        directory = root / "kicad-tools/history"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = hashlib.sha256(
            os.fsencode(project.root.resolve() / project.stem)
        ).hexdigest()
        self.path = directory / f"{key}.sqlite3"
        self.path.touch(mode=0o600, exist_ok=True)
        self.saved = {}
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                number INTEGER PRIMARY KEY, created TEXT NOT NULL, source TEXT NOT NULL,
                request TEXT NOT NULL, image BLOB NOT NULL, automatic INTEGER, multiple INTEGER,
                state TEXT NOT NULL, summary TEXT DEFAULT '', error TEXT DEFAULT '',
                specs TEXT DEFAULT '[]', choice INTEGER DEFAULT 0, reviewed_source TEXT, undo_record TEXT
            )""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            if "reviewed_source" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN reviewed_source TEXT")
            if "undo_record" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN undo_record TEXT")
            db.execute(
                "CREATE TABLE IF NOT EXISTS session (id INTEGER PRIMARY KEY, data TEXT)"
            )
            # Keep the archive index separate so migration never copies PNG blobs.
            db.execute("""CREATE TABLE IF NOT EXISTS members (
                number INTEGER PRIMARY KEY AUTOINCREMENT, root INTEGER,
                archived INTEGER NOT NULL DEFAULT 0, owner INTEGER
            )""")
            for row in db.execute("""SELECT number, request FROM jobs
                                     WHERE number NOT IN (SELECT number FROM members)
                                     ORDER BY number"""):
                add_member(db, json.loads(row["request"]), row["number"])

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=0.35)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def accept(self, job, source):
        # One commit owns both the outgoing snapshot and the consumed draft.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            number, root = add_member(db, job.request)
            db.execute(
                """INSERT INTO jobs(number, created, source, request, image, automatic, multiple, state)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    number,
                    job.created,
                    source,
                    encode(job.request),
                    job.image,
                    job.automatic,
                    job.multiple,
                    State.QUEUED.name,
                ),
            )
            row = db.execute("SELECT data FROM session WHERE id=1").fetchone()
            session = json.loads(row[0]) if row else {}
            if "notifications" in session:
                save_session(db, {"notifications": session["notifications"]})
            else:
                db.execute("DELETE FROM session")
        job.number, job.root_number = number, root
        self.saved[job.number] = (job.state, job.index, job.reviewed_source)

    def set_archived(self, jobs, archived: bool):
        self._change_thread(jobs, archived=archived)
        for job in jobs:
            job.archived = archived

    def delete_thread(self, jobs):
        self._change_thread(jobs, delete=True)
        for job in jobs:
            self.saved.pop(job.number, None)

    def _change_thread(self, jobs, *, archived=False, delete=False):
        """Validate the whole thread and update it with its draft in one transaction."""
        numbers = {j.number for j in jobs}
        if not jobs or len(numbers) != len(jobs) or any(j.working for j in jobs):
            raise sqlite3.IntegrityError("処理が完了したスレッドを選択してください")
        root = jobs[0].root_number
        # Restore and permanent removal both require a previously archived thread.
        expected = not archived
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT number, archived, owner FROM members WHERE root=?", (root,)
            ).fetchall()
            if (
                numbers != {row["number"] for row in rows}
                or any(j.root_number != root or j.archived != expected for j in jobs)
                or any(row["archived"] != expected for row in rows)
            ):
                raise sqlite3.IntegrityError(
                    "スレッドが更新されました。再読込してください"
                )
            if any(r["owner"] and Path(f"/proc/{r['owner']}").exists() for r in rows):
                raise sqlite3.IntegrityError(
                    "別の画面で処理中です。完了後に再読込してください"
                )
            if delete:
                db.execute(
                    "DELETE FROM jobs WHERE number IN (SELECT number FROM members WHERE root=?)",
                    (root,),
                )
                db.execute("DELETE FROM members WHERE root=?", (root,))
            else:
                db.execute(
                    "UPDATE members SET archived=? WHERE root=?", (archived, root)
                )
            row = db.execute("SELECT data FROM session WHERE id=1").fetchone()
            if row:
                draft = json.loads(row[0])
                if draft.get("selected") in numbers:
                    draft["selected"] = None
                save_session(db, draft)

    def image(self, number):
        with self.connect() as db:
            row = db.execute(
                "SELECT image FROM jobs WHERE number=?", (number,)
            ).fetchone()
            if not row:
                raise sqlite3.IntegrityError(
                    "この依頼は削除されました。再読込してください"
                )
            return row[0]

    def save(self, jobs, session=None):
        changed = [
            j
            for j in jobs
            if self.saved.get(j.number) != (j.state, j.index, j.reviewed_source)
        ]
        if not changed and session is None:
            return
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for job in changed:
                record = encode(job.undo_record) if job.undo_record else None
                # Stale review windows must not replace a completed save, or
                # clear the owner while another window is undoing that save.
                previous = self.saved.get(job.number)
                if (
                    previous
                    and previous[0] not in RESTORE_FROM
                    and job.state not in RESTORE_FROM
                ):
                    finalized = db.execute(
                        "SELECT 1 FROM jobs WHERE number=? AND state IN (?, ?, ?, ?)",
                        (
                            job.number,
                            State.APPLIED.name,
                            State.REVERTING.name,
                            State.REVERTED.name,
                            State.REAPPLYING.name,
                        ),
                    ).fetchone()
                    if finalized:
                        raise sqlite3.IntegrityError(
                            "保存履歴が更新されました。再読込してください"
                        )
                if job.state in RESTORE_FROM:
                    # A second window must not claim an old or already undone save.
                    row = db.execute(
                        """SELECT 1 FROM jobs JOIN members USING(number)
                           WHERE number=? AND state=? AND owner IS NULL
                           AND archived=0 AND undo_record=?""",
                        (job.number, RESTORE_FROM[job.state].name, record),
                    ).fetchone()
                    if not row:
                        raise sqlite3.IntegrityError(
                            "保存履歴が更新されました。再読込してください"
                        )
                updated = db.execute(
                    "UPDATE members SET owner=? WHERE number=? AND archived=?",
                    (os.getpid() if job.working else None, job.number, job.archived),
                )
                if not updated.rowcount:
                    raise sqlite3.IntegrityError(
                        "依頼履歴が更新されました。再読込してください"
                    )
                # An interrupted recheck can be repeated without contacting Codex.
                state = job.state
                if job.specs and state in (State.QUEUED, State.RUNNING):
                    state = State.SAVED
                db.execute(
                    """UPDATE jobs SET state=?, summary=?, error=?, specs=?, choice=?, reviewed_source=?, undo_record=?
                       WHERE number=?""",
                    (
                        state.name,
                        job.summary,
                        job.error,
                        encode(job.specs),
                        job.index,
                        job.reviewed_source,
                        record,
                        job.number,
                    ),
                )
            if session is not None:
                save_session(db, session)
        self.saved.update(
            (j.number, (j.state, j.index, j.reviewed_source)) for j in changed
        )

    def load(self, source, *, project=None):
        queue = JobQueue()
        with self.connect() as db:
            db.execute("BEGIN")
            session = db.execute("SELECT data FROM session WHERE id=1").fetchone()
            draft = json.loads(session[0]) if session else {}
            for row in db.execute("""SELECT number, created, source, request, automatic, multiple,
                                      state, summary, error, specs, choice, root, archived,
                                      reviewed_source, undo_record
                                      FROM jobs JOIN members USING(number) ORDER BY number"""):
                current = (row["reviewed_source"] or row["source"]) == source
                job = Job(
                    row["number"],
                    queue.revision if current else -1,
                    json.loads(row["request"]),
                    b"",
                    bool(row["automatic"]),
                    bool(row["multiple"]),
                    state=State[row["state"]],
                    created=row["created"],
                    summary=row["summary"],
                    error=row["error"],
                    specs=json.loads(row["specs"]),
                    index=row["choice"],
                    root_number=row["root"],
                    archived=bool(row["archived"]),
                    reviewed_source=row["reviewed_source"],
                    undo_record=json.loads(row["undo_record"])
                    if row["undo_record"]
                    else None,
                )
                # Never resume a model call or a write just because the document was opened.
                if job.state in (State.QUEUED, State.RUNNING, *WRITE_STATES):
                    job.retire(State.INTERRUPTED)
                elif job.state in (State.REVIEW, State.READY, State.SAVED):
                    if current and job.specs:
                        job.state = State.SAVED
                        if not job.archived:
                            job.previous = project
                    else:
                        job.retire(State.STALE)
                queue.jobs.append(job)
                self.saved[job.number] = (job.state, job.index, job.reviewed_source)
        if draft.get("source") != source:
            draft = {
                k: draft[k] for k in ("selected", "text", "notifications") if k in draft
            }
        elif draft.get("reply_to"):
            draft["reply_to"]["revision"] = queue.revision
        return queue, draft

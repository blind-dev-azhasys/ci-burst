"""Run the waiting jobs of one Forgejo repository on GitHub-hosted runners.

Forgejo stays the only scheduler and the only result authority. For a job that has waited long enough, ``apply``
dispatches one workflow run in the GitHub mirror of the same project. That run registers an ephemeral Forgejo
runner and takes exactly that job by its handle, so no Forgejo workflow changes.

Each pass first reconciles its own runs, then reads the queue, then dispatches. A dispatch is written to the
ledger before it is sent and its full timeout is reserved from the monthly budget; a run that finishes is
settled to the minutes that GitHub billed. An unreadable queue or run list starts nothing.
"""

import fcntl
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

from .errors import ObservationRefusal, Refusal, StateRefusal
from .forgejo import ForgejoObserver, ForgejoRegistrations
from .overflow_github import GitHubActions

#: The run name that the workflow gives itself, so that a run can be matched to its ledger row.
RUN_PREFIX = "ci-burst "
#: The name of the Forgejo runner that the worker registers.
RUNNER_PREFIX = "ovf-"
#: A dispatch with no run after this long is taken as lost. Its reservation stays spent.
LOST_AFTER_SECONDS = 600
#: A lost dispatch is looked for this long, in case its run shows up late.
LOOK_FOR_LOST_SECONDS = 86_400
#: Settled rows and first sights older than this are dropped.
KEEP_SECONDS = 62 * 86_400
#: GitHub's clock and this host's may differ.
CLOCK_MARGIN_SECONDS = 600
#: States of a run that may still use minutes.
OPEN = ("dispatching", "dispatched", "running")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen (handle TEXT PRIMARY KEY, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    key TEXT PRIMARY KEY, handle TEXT NOT NULL, pool TEXT NOT NULL, state TEXT NOT NULL, run_id INTEGER,
    created INTEGER NOT NULL, month TEXT NOT NULL, reserved INTEGER NOT NULL, spent INTEGER NOT NULL DEFAULT 0,
    conclusion TEXT, cancel_sent INTEGER NOT NULL DEFAULT 0, pruned INTEGER NOT NULL DEFAULT 0
);
"""


class Ledger:
    """The durable record of what was dispatched and what it cost."""

    def __init__(self, path):
        self.path = path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Autocommit: a dispatch must be on disk before the request that it describes.
            self.db = sqlite3.connect(path, timeout=10, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            self.db.executescript(_SCHEMA)
        except (OSError, sqlite3.Error) as error:
            raise StateRefusal("STATE_UNREADABLE", type(error).__name__) from None

    def rows(self, where="1", *values):
        return self.db.execute(f"SELECT * FROM runs WHERE {where} ORDER BY created, key", values).fetchall()  # noqa: S608

    def open_runs(self):
        return self.rows("state IN (?, ?, ?)", *OPEN)

    def add(self, key, handle, pool, created, reserved):
        self.db.execute(
            "INSERT INTO runs (key, handle, pool, state, created, month, reserved) VALUES (?,?,?,?,?,?,?)",
            (key, handle, pool, "dispatching", created, month_of(created), reserved),
        )

    def update(self, key, **values):
        columns = ", ".join(f"{name} = ?" for name in values)
        self.db.execute(f"UPDATE runs SET {columns} WHERE key = ?", (*values.values(), key))  # noqa: S608

    def used(self, month):
        """Budget units of a month: what finished runs cost and what open and lost runs reserve."""
        return self.db.execute(
            "SELECT COALESCE(SUM(CASE WHEN state IN ('done') THEN spent WHEN state = 'rejected' THEN 0 "
            "ELSE reserved END), 0) FROM runs WHERE month = ?",
            (month,),
        ).fetchone()[0]

    def attempts(self, handle):
        return self.db.execute(
            "SELECT COUNT(*) FROM runs WHERE handle = ? AND state != 'rejected'", (handle,)
        ).fetchone()[0]

    def first_seen(self, handle, now):
        self.db.execute(
            "INSERT INTO seen VALUES (?, ?, ?) ON CONFLICT(handle) DO UPDATE SET last_seen = excluded.last_seen",
            (handle, now, now),
        )
        return self.db.execute("SELECT first_seen FROM seen WHERE handle = ?", (handle,)).fetchone()[0]

    def trim(self, now):
        self.db.execute("DELETE FROM seen WHERE last_seen < ?", (now - KEEP_SECONDS,))
        self.db.execute(
            "DELETE FROM runs WHERE created < ? AND state NOT IN (?, ?, ?)", (now - KEEP_SECONDS, *OPEN)
        )


def month_of(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m")


@contextmanager
def _single_writer(database):
    """Hold the lock of this deployment, or refuse: two passes could both dispatch one job."""
    database.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{database}.lock", "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise StateRefusal("STATE_LOCKED", "another pass is running") from None
        yield


class Overflow:
    """``observer``, ``github``, ``clock`` and ``new_key`` are test seams."""

    def __init__(self, config, *, observer=None, github=None, clock=time.time, new_key=None, environ=None):
        self.config = config
        self.clock = clock
        self.environ = os.environ if environ is None else environ
        labels = tuple(sorted({label for pool in config.pools for label in pool.labels}))
        view = SimpleNamespace(forgejo=config.forgejo, worker=SimpleNamespace(labels=labels))
        self.observer = observer or ForgejoObserver(view, environ=self.environ)
        self.github = github or GitHubActions(config.github, environ=self.environ)
        self.new_key = new_key or (lambda: uuid.uuid4().hex[:20])
        self.ledger = Ledger(config.database)

    # -- commands -------------------------------------------------------
    def plan(self):
        """What ``apply`` would do now. It sends no mutation; it records when a job was first seen."""
        return self._pass(mutate=False)

    def apply(self):
        with _single_writer(self.config.database):
            return self._pass(mutate=True)

    def status(self):
        now = int(self.clock())
        used = self.ledger.used(month_of(now))
        return {
            "decision": "status",
            "month": month_of(now),
            "budget_minutes": self.config.limits.monthly_minutes,
            "used_and_reserved_minutes": used,
            "open_runs": [_public(row) for row in self.ledger.open_runs()],
            "recent_runs": [_public(row) for row in self.ledger.rows("state NOT IN (?, ?, ?)", *OPEN)[-20:]],
        }

    def write_metrics(self, path):
        """Replace ``path`` with a Prometheus textfile of the month's minutes and the open runs."""
        now = int(self.clock())
        label = f'deployment="{self.config.deployment}"'
        open_runs = self.ledger.open_runs()
        lines = [
            "# TYPE ci_burst_overflow_minutes_used gauge",
            f"ci_burst_overflow_minutes_used{{{label}}} {self.ledger.used(month_of(now))}",
            "# TYPE ci_burst_overflow_minutes_budget gauge",
            f"ci_burst_overflow_minutes_budget{{{label}}} {self.config.limits.monthly_minutes}",
            "# TYPE ci_burst_overflow_open_runs gauge",
            *(
                f'ci_burst_overflow_open_runs{{{label},pool="{pool.name}"}} '
                f"{sum(row['pool'] == pool.name for row in open_runs)}"
                for pool in self.config.pools
            ),
            "# TYPE ci_burst_overflow_written_timestamp_seconds gauge",
            f"ci_burst_overflow_written_timestamp_seconds{{{label}}} {now}",
        ]
        temporary = f"{path}.tmp"
        with open(temporary, "w") as handle:
            handle.write("\n".join(lines) + "\n")
        os.replace(temporary, path)

    def stop(self, *, apply=False):
        """The off switch: cancel every open run. Stop the timer that runs ``apply`` first."""
        with _single_writer(self.config.database):
            result = {"decision": "planned", "would_cancel": [], "cancelled": [], "failed": []}
            # Also in a dry run: it records run ids and settles what ended, in the ledger only.
            self._reconcile(int(self.clock()), {"reconciled": [], "cancelled": []}, mutate=True)
            for row in self.ledger.open_runs():
                if row["run_id"] is None:
                    # No run is known yet; the next call finds it.
                    result["failed"].append({"key": row["key"], "reason": "run_not_yet_listed"})
                elif not apply:
                    result["would_cancel"].append(row["key"])
                else:
                    self._cancel(row, result)
            if apply:
                result["decision"] = "cleanup_failed" if result["failed"] else "stopped"
            return result

    def prune(self, *, apply=False, client=None):
        """Delete the offline registrations of workers whose run has ended without their runner leaving."""
        forge = self.config.forgejo
        if forge.cleanup_token_env is None and forge.cleanup_token_file is None:
            return {"decision": "disabled"}
        client = client or ForgejoRegistrations(
            forge.base_url, forge.repository, forge.cleanup_token_env, environ=self.environ,
            timeout_seconds=forge.timeout_seconds, max_response_bytes=forge.max_response_bytes,
            token_file=forge.cleanup_token_file,
        )
        report = {"decision": "planned", "would_delete": [], "deleted": [], "failed": []}
        with _single_writer(self.config.database):
            ended = {RUNNER_PREFIX + row["key"]: row["key"] for row in
                     self.ledger.rows("state IN ('done', 'lost') AND pruned = 0")}
            listed = self.observer.registrations()
            for registration in listed:
                key = ended.get(registration.name)
                if key is None or registration.status != "offline" or not registration.ephemeral:
                    continue
                if not apply:
                    report["would_delete"].append(registration.id)
                    continue
                try:
                    client.delete(registration.id)
                except Refusal as refusal:
                    report["failed"].append({"id": registration.id, **refusal.as_dict()})
                    continue
                report["deleted"].append(registration.id)
                self.ledger.update(key, pruned=1)
        if apply:
            report["decision"] = "prune_failed" if report["failed"] else "pruned"
        return report

    # -- one pass -------------------------------------------------------
    def _pass(self, *, mutate):
        now = int(self.clock())
        result = {"decision": "idle", "dispatched": [], "would_dispatch": [], "held": {}, "reconciled": [],
                  "cancelled": [], "refusals": []}
        try:
            self.github.require_private_repository()
            self._reconcile(now, result, mutate=mutate)
        except Refusal as refusal:
            # Without the run list, the running count is unknown.
            result["decision"] = "refused"
            result["refusals"].append(refusal.as_dict())
            return result
        try:
            observation = self.observer.observe()
        except ObservationRefusal as refusal:
            result["decision"] = "refused"
            result["refusals"].append(refusal.as_dict())
            return result
        waiting = {attempt.handle: attempt for attempt in observation.attempts}
        if mutate:
            self._cancel_unneeded(now, waiting, result)
        self._admit(now, waiting, result, mutate=mutate)
        if mutate:
            self.ledger.trim(now)
        month = month_of(now)
        result["budget"] = {
            "month": month,
            "used_and_reserved_minutes": self.ledger.used(month),
            "monthly_minutes": self.config.limits.monthly_minutes,
        }
        if result["refusals"]:
            result["decision"] = "launch_failed"
        elif result["dispatched"]:
            result["decision"] = "launched"
        elif result["would_dispatch"]:
            result["decision"] = "would_launch"
        return result

    def _reconcile(self, now, result, *, mutate):
        """Match the open rows, and the recently lost ones, to GitHub runs and settle what has ended."""
        rows = self.ledger.rows(
            "state IN (?, ?, ?) OR (state = 'lost' AND created >= ?)", *OPEN, now - LOOK_FOR_LOST_SECONDS
        )
        if not rows:
            return
        since = min(row["created"] for row in rows) - CLOCK_MARGIN_SECONDS
        listed, complete = self.github.runs(since)
        by_key = {
            run["display_title"][len(RUN_PREFIX):]: run
            for run in listed
            if run["display_title"].startswith(RUN_PREFIX)
        }
        for row in rows:
            run = by_key.get(row["key"])
            if run is None and row["run_id"] is not None:
                run = self.github.run(row["run_id"])
                if run is None:  # deleted: its cost is unknown, so the reservation stays
                    self._settle(row, result, "deleted", row["reserved"], mutate=mutate)
                    continue
            if run is None:
                if complete and row["state"] != "lost" and now - row["created"] >= LOST_AFTER_SECONDS:
                    result["reconciled"].append({"key": row["key"], "state": "lost"})
                    if mutate:
                        self.ledger.update(row["key"], state="lost")
                continue
            if run["status"] == "completed":
                pool = next((pool for pool in self.config.pools if pool.name == row["pool"]), None)
                spent = pool.cost(self.github.minutes(run["id"])) if pool else row["reserved"]
                self._settle(row, result, run.get("conclusion"), spent, run_id=run["id"], mutate=mutate)
            elif mutate:
                state = "running" if run["status"] == "in_progress" else "dispatched"
                self.ledger.update(row["key"], state=state, run_id=run["id"])

    def _settle(self, row, result, conclusion, spent, *, run_id=None, mutate):
        result["reconciled"].append({"key": row["key"], "state": "done", "conclusion": conclusion, "minutes": spent})
        if mutate:
            self.ledger.update(row["key"], state="done", run_id=run_id or row["run_id"], spent=spent,
                               conclusion=conclusion)

    def _cancel_unneeded(self, now, waiting, result):
        """Cancel a run that GitHub has not started, when its job is taken elsewhere or it waits too long."""
        for row in self.ledger.rows("state = 'dispatched' AND run_id IS NOT NULL AND cancel_sent = 0"):
            taken = row["handle"] not in waiting
            if taken or now - row["created"] >= self.config.limits.start_timeout_seconds:
                # The list can lag: a run that just started may be the one that took the job.
                try:
                    current = self.github.run(row["run_id"])
                except Refusal as refusal:
                    result["refusals"].append({"key": row["key"], **refusal.as_dict()})
                    continue
                if current is not None and current["status"] == "in_progress":
                    continue
                self._cancel(row, result, "job_not_waiting" if taken else "start_timeout")

    def _cancel(self, row, result, why="stop"):
        try:
            self.github.cancel(row["run_id"])
        except Refusal as refusal:
            result["refusals" if "refusals" in result else "failed"].append({"key": row["key"], **refusal.as_dict()})
            return
        self.ledger.update(row["key"], cancel_sent=1)
        result["cancelled"].append({"key": row["key"], "why": why})

    def _admit(self, now, waiting, result, *, mutate):
        limits = self.config.limits
        open_runs = self.ledger.open_runs()
        busy = {row["handle"] for row in open_runs}
        running = {}
        for row in open_runs:
            running[row["pool"]] = running.get(row["pool"], 0) + 1
        total = len(open_runs)
        month = month_of(now)
        used = self.ledger.used(month)

        def hold(reason):
            result["held"][reason] = result["held"].get(reason, 0) + 1

        # Oldest first, so that no job starves behind newer ones.
        ages = {handle: self.ledger.first_seen(handle, now) for handle in waiting}
        for handle in sorted(waiting, key=lambda handle: (ages[handle], waiting[handle].job_id)):
            attempt = waiting[handle]
            pool = self.config.pool_for(attempt.labels, attempt.name)
            if pool is None:
                hold("no_pool_admits_it")
                continue
            if handle in busy:
                hold("already_dispatched")
                continue
            if now - ages[handle] < limits.min_queue_wait_seconds:
                hold("waiting_for_the_forge_runners")
                continue
            if self.ledger.attempts(handle) >= limits.max_dispatches_per_job:
                hold("dispatch_limit_reached")
                continue
            if total >= limits.max_running or running.get(pool.name, 0) >= pool.max_running:
                hold("max_running_reached")
                continue
            reservation = pool.cost(pool.workflow_timeout_minutes)
            if used + reservation > limits.monthly_minutes:
                hold("monthly_budget_reached")
                continue
            total += 1
            running[pool.name] = running.get(pool.name, 0) + 1
            used += reservation
            if not mutate:
                result["would_dispatch"].append({"handle": handle, "pool": pool.name})
                continue
            if not self._dispatch(now, handle, pool, reservation, result):
                return  # GitHub refuses or cannot be reached: the next pass tries again.

    def _dispatch(self, now, handle, pool, reservation, result):
        key = self.new_key()
        self.ledger.add(key, handle, pool.name, now, reservation)
        try:
            self.github.dispatch({
                "key": key,
                "handle": handle,
                "runs_on": pool.runs_on,
                "labels": pool.runner_labels,
                "job_env": json.dumps(dict(pool.env)),
                "job_timeout_minutes": str(pool.job_timeout_minutes),
                "workflow_timeout_minutes": str(pool.workflow_timeout_minutes),
            })
        except Refusal as refusal:
            if not refusal.uncertain:
                self.ledger.update(key, state="rejected")
            result["refusals"].append({"key": key, **refusal.as_dict()})
            return False
        self.ledger.update(key, state="dispatched")
        result["dispatched"].append({"key": key, "handle": handle, "pool": pool.name})
        return True


def _public(row):
    return {name: row[name] for name in
            ("key", "handle", "pool", "state", "run_id", "created", "reserved", "spent", "conclusion")}

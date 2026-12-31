"""Read-only observation of the queued jobs of one GitHub repository.

Experimental: ``plan`` uses it for a ``[github]`` configuration, and
``python -m ci_burst.github`` prints what one read found. It sends GET requests only, and an unreadable, unexpected or
incomplete answer refuses, never counts as an empty queue.
"""

import argparse
import json
import os
import re
import sys

from .errors import ObservationRefusal, Refusal
from .forgejo import Attempt, Observation, UrllibTransport, _configured_token, _decode_json

CONTRACT = "github-2022-11-28-actions-jobs"
API = "https://api.github.com"
PAGE = 100
#: One request is made for each unfinished run, so the number of runs is bounded.
MAX_RUNS = 50
#: A queued job can belong to a run that already has another job in progress.
RUN_STATUSES = ("queued", "in_progress")
RUNNABLE_STATUS = "queued"
BLOCKED_STATUSES = frozenset({"waiting", "pending", "requested"})
ASSIGNED_OR_TERMINAL_STATUSES = frozenset({"in_progress", "completed"})
_REPOSITORY = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*")
_TOKEN = re.compile(r"[A-Za-z0-9_]{1,512}")


class GitHubObserver:
    def __init__(self, repository, labels, token, transport=None):
        if not _REPOSITORY.fullmatch(repository):
            raise ObservationRefusal("GITHUB_REPOSITORY_INVALID", "expected owner/name")
        if not token or not _TOKEN.fullmatch(token):
            raise ObservationRefusal("GITHUB_TOKEN_INVALID")
        self._base = f"{API}/repos/{repository}/actions"
        self._labels = frozenset(label.lower() for label in labels)
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ci-burst",
        }
        self._transport = transport or UrllibTransport(10, 8_000_000)

    def _list(self, url, key):
        """Return one complete list, or refuse when it does not fit in one page."""
        try:
            body = self._transport.get(url, self._headers)
        except ObservationRefusal as refusal:
            reason = refusal.reason.replace("FORGEJO_", "GITHUB_")
            raise ObservationRefusal(reason, refusal.detail) from None
        payload = _decode_json(body, "GITHUB_INVALID_JSON")
        records = payload.get(key) if isinstance(payload, dict) else None
        total = payload.get("total_count") if isinstance(payload, dict) else None
        if not isinstance(records, list) or type(total) is not int:
            raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", key)
        if total > len(records):
            raise ObservationRefusal("GITHUB_RESPONSE_INCOMPLETE", f"{key}: {len(records)} of {total}")
        return records

    def _run_ids(self):
        ids = set()
        for status in RUN_STATUSES:
            for run in self._list(f"{self._base}/runs?status={status}&per_page={PAGE}", "workflow_runs"):
                if not isinstance(run, dict) or type(run.get("id")) is not int:
                    raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "workflow run")
                ids.add(run["id"])
        if len(ids) > MAX_RUNS:
            raise ObservationRefusal("GITHUB_TOO_MANY_RUNS", f"{len(ids)} unfinished runs, limit {MAX_RUNS}")
        return sorted(ids)

    def observe(self):
        attempts = {}
        seen = blocked = assigned = incompatible = running = 0
        for run_id in self._run_ids():
            for job in self._list(f"{self._base}/runs/{run_id}/jobs?filter=latest&per_page={PAGE}", "jobs"):
                job_id, attempt, status, labels = _job(job)
                seen += 1
                supported = bool(labels) and labels <= self._labels
                if status in BLOCKED_STATUSES:
                    blocked += 1
                elif status != RUNNABLE_STATUS:
                    assigned += 1
                    running += status == "in_progress" and supported
                elif not supported:
                    incompatible += 1
                else:
                    attempts[job_id] = Attempt(
                        handle=f"{job_id}-{attempt}", job_id=job_id, attempt=attempt,
                        status=status, labels=tuple(sorted(labels)), needs=(),
                    )
        return Observation(
            contract=CONTRACT,
            attempts=tuple(attempts[job_id] for job_id in sorted(attempts)),
            seen=seen,
            blocked=blocked,
            assigned=assigned,
            incompatible=incompatible,
            duplicates=0,
            running=running,
        )


class ConfiguredGitHubObserver:
    """The controller's observer for ``[github]``: it reads the token at each observation."""

    def __init__(self, config, transport=None, environ=None):
        self._config = config
        self._transport = transport
        self._environ = os.environ if environ is None else environ

    def observe(self):
        github = self._config.github
        try:
            token = _configured_token(github.token_env, github.token_file, self._environ)
        except ObservationRefusal as refusal:
            raise ObservationRefusal(refusal.reason.replace("FORGEJO_", "GITHUB_"), refusal.detail) from None
        transport = self._transport or UrllibTransport(github.timeout_seconds, github.max_response_bytes)
        return GitHubObserver(github.repository, self._config.worker.labels, token, transport).observe()


def _job(job):
    """Return ``(id, attempt, status, lower-case labels)`` of one job record."""
    if not isinstance(job, dict):
        raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "job")
    job_id, attempt, status, labels = (job.get(name) for name in ("id", "run_attempt", "status", "labels"))
    if type(job_id) is not int or type(attempt) is not int or not isinstance(labels, list):
        raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "job")
    if not all(isinstance(label, str) for label in labels):
        raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "job labels")
    if status not in BLOCKED_STATUSES | ASSIGNED_OR_TERMINAL_STATUSES | {RUNNABLE_STATUS}:
        raise ObservationRefusal("GITHUB_UNKNOWN_STATUS", "job")
    return job_id, attempt, status, frozenset(label.lower() for label in labels)


def main(argv=None, environ=os.environ, transport=None):
    parser = argparse.ArgumentParser(prog="python -m ci_burst.github", description=__doc__.splitlines()[0])
    parser.add_argument("--repository", required=True, help="owner/name")
    parser.add_argument("--label", action="append", required=True, help="a label of the worker; repeat for each")
    parser.add_argument("--token-env", default="GITHUB_TOKEN", help="variable that holds a read-only token")
    args = parser.parse_args(argv)
    try:
        observer = GitHubObserver(args.repository, args.label, environ.get(args.token_env), transport)
        observation = observer.observe()
    except Refusal as refusal:
        print(json.dumps(refusal.as_dict()), file=sys.stderr)
        return 2
    print(json.dumps(observation.as_dict(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

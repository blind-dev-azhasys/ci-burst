"""The few GitHub Actions calls of the overflow: dispatch a worker, list the runs, cancel one.

The token needs "Actions: read and write" on the one mirror repository, and nothing else.
"""

import json
import os
import urllib.parse
from datetime import datetime, timezone

from .errors import ObservationRefusal, ProviderRefusal
from .forgejo import UrllibTransport, _configured_token, _decode_json

API = "https://api.github.com"
PAGE = 100
#: The listing stops here; a tracked run that is older is read by its id.
MAX_PAGES = 10
_CLIENT_ERRORS = tuple(f"HTTP 4{code:02d}" for code in range(100))


class GitHubActions:
    def __init__(self, target, transport=None, environ=None):
        self._target = target
        self._environ = os.environ if environ is None else environ
        self._transport = transport or UrllibTransport(target.timeout_seconds, target.max_response_bytes)
        self._repository = f"{API}/repos/{target.repository}"

    def _headers(self):
        try:
            token = _configured_token(self._target.token_env, self._target.token_file, self._environ)
        except ObservationRefusal as refusal:
            raise _github(refusal) from None
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ci-burst",
        }

    def _get(self, url):
        try:
            body = self._transport.get(url, self._headers())
        except ObservationRefusal as refusal:
            raise _github(refusal) from None
        payload = _decode_json(body, "GITHUB_INVALID_JSON")
        if not isinstance(payload, dict):
            raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "expected an object")
        return payload

    def require_private_repository(self):
        """Refuse a public mirror: its run logs are public, and they run another forge's jobs."""
        repository = self._get(self._repository)
        # "internal" counts as private in the API, but everyone in the enterprise can read its logs.
        if repository.get("private") is not True or repository.get("visibility", "private") != "private":
            raise ObservationRefusal("GITHUB_REPOSITORY_NOT_PRIVATE", self._target.repository)

    def dispatch(self, inputs):
        """Start one worker. A refusal that is not ``uncertain`` proves that no run was created."""
        workflow = urllib.parse.quote(self._target.workflow)
        data = json.dumps({"ref": self._target.ref, "inputs": inputs}).encode()
        try:
            self._transport.post(
                f"{self._repository}/actions/workflows/{workflow}/dispatches", self._headers(), data, accepted=204
            )
        except ObservationRefusal as refusal:
            rejected = refusal.detail in _CLIENT_ERRORS
            converted = _github(refusal)
            raise ProviderRefusal(converted.reason, converted.detail, uncertain=not rejected) from None

    def runs(self, since, until=None):
        """Return ``(runs, complete)``: dispatched runs of the workflow from the epoch time ``since``, newest first.

        ``complete`` is ``False`` when there are more than the listing reads, so absence proves nothing.
        """
        created = f">={_stamp(since)}" if until is None else f"{_stamp(since)}..{_stamp(until)}"
        workflow = urllib.parse.quote(self._target.workflow)
        found = []
        for page in range(1, MAX_PAGES + 1):
            query = urllib.parse.urlencode(
                {"event": "workflow_dispatch", "created": created, "per_page": PAGE, "page": page}
            )
            payload = self._get(f"{self._repository}/actions/workflows/{workflow}/runs?{query}")
            records = payload.get("workflow_runs")
            if not isinstance(records, list):
                raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "workflow_runs")
            found += [_run(record) for record in records]
            if len(records) < PAGE:
                return found, True
        return found, False

    def run(self, run_id):
        """One run by its id, or ``None`` when it was deleted."""
        try:
            return _run(self._get(f"{self._repository}/actions/runs/{run_id}"))
        except ObservationRefusal as refusal:
            if refusal.detail == "HTTP 404":
                return None
            raise

    def minutes(self, run_id):
        """The billed minutes of a finished run: each job's time, rounded up to whole minutes."""
        payload = self._get(f"{self._repository}/actions/runs/{run_id}/jobs?filter=all&per_page={PAGE}")
        jobs = payload.get("jobs")
        if not isinstance(jobs, list):
            raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "jobs")
        total = 0
        for job in jobs:
            try:
                # A job that was cancelled before it had a runner was not billed.
                if not job.get("runner_id"):
                    continue
                seconds = (_time(job["completed_at"]) - _time(job["started_at"])).total_seconds()
            except (AttributeError, KeyError, TypeError, ValueError):
                raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "job times") from None
            total += max(1, int((seconds + 59) // 60))
        return total

    def cancel(self, run_id):
        """Ask GitHub to cancel a run. A run that already ended (409) counts as done."""
        try:
            self._transport.post(f"{self._repository}/actions/runs/{run_id}/cancel", self._headers(), b"", accepted=202)
        except ObservationRefusal as refusal:
            if refusal.detail != "HTTP 409":
                raise _github(refusal) from None


def _run(record):
    if (
        not isinstance(record, dict)
        or type(record.get("id")) is not int
        or not isinstance(record.get("display_title"), str)
        or not isinstance(record.get("status"), str)
    ):
        raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "workflow run")
    return record


def _stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _github(refusal):
    """The shared transport's refusal under its GitHub reason code."""
    return ObservationRefusal(refusal.reason.replace("FORGEJO_", "GITHUB_"), refusal.detail)

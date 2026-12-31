"""Register one just-in-time GitHub runner for one worker and store its config for that worker only.

Experimental: ``apply`` calls it once for an instance that its own launch request returned, when
``github.qualification`` is ``live-verified``.
``bootstrap-github.sh`` reads the stored value from ``/ci-burst/runner/jitconfig/<instance-id>``.

The config holds the runner's own credential: neither it nor the token is put in a log or a refusal.
The token needs administrator access to the repository, so it is not the read-only token of the queue.

A standard SSM parameter holds 4096 characters and an encoded config can be longer. A longer value is
stored as an advanced parameter (up to 8192 characters, which AWS charges for); above that it refuses.
"""

import json
import os
import re
from types import SimpleNamespace

from .aws import Aws, _setup_failures, _translate
from .errors import ObservationRefusal, ProviderRefusal, Refusal
from .forgejo import UrllibTransport, _configured_token, _decode_json
from .github import _REPOSITORY, _TOKEN, API

PARAMETER_PREFIX = "/ci-burst/runner/jitconfig/"
STANDARD_LIMIT = 4096
ADVANCED_LIMIT = 8192
#: The runner group that every repository has.
DEFAULT_RUNNER_GROUP = 1
#: The tag that the worker policy compares with ``ec2:SourceInstanceARN``.
INSTANCE_TAG = "ci-burst:instance-arn"
#: A listing longer than this refuses.
MAX_RUNNER_PAGES = 10
#: A parameter listing longer than this refuses (10 parameters a page).
MAX_PARAMETER_PAGES = 100
#: The same shapes as bootstrap-github.sh accepts.
_INSTANCE_ID = re.compile(r"i-[0-9a-f]{8,32}")
_CONFIG = re.compile(r"[A-Za-z0-9+/]+={0,2}")


class GitHubRunners:
    """Create and delete just-in-time runner registrations of one repository."""

    def __init__(self, repository, token, transport=None, runner_group_id=DEFAULT_RUNNER_GROUP):
        if not _REPOSITORY.fullmatch(repository):
            raise ObservationRefusal("GITHUB_REPOSITORY_INVALID", "expected owner/name")
        if not token or not _TOKEN.fullmatch(token):
            raise ObservationRefusal("GITHUB_TOKEN_INVALID")
        self._base = f"{API}/repos/{repository}/actions/runners"
        self._group = runner_group_id
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ci-burst",
        }
        self._transport = transport or UrllibTransport(10, 1_000_000)

    def create(self, name, labels):
        """Return ``(runner id, encoded config)`` of a new runner.

        An ``uncertain`` refusal means that a runner with this name may be registered. An answer that names
        a runner id but is otherwise wrong removes that runner before it refuses.
        """
        request = {"name": name, "runner_group_id": self._group, "labels": list(labels)}
        try:
            body = self._transport.post(f"{self._base}/generate-jitconfig", self._headers, json.dumps(request).encode())
        except ObservationRefusal as refusal:
            # Only a client error status proves that GitHub created nothing.
            rejected = refusal.reason == "FORGEJO_UNEXPECTED_STATUS" and refusal.detail.startswith("HTTP 4")
            raise _github(refusal, uncertain=not rejected) from None
        try:
            payload = _decode_json(body, "GITHUB_INVALID_JSON")
        except ObservationRefusal as refusal:
            raise ObservationRefusal(refusal.reason, f"runner {name} may be registered", uncertain=True) from None
        runner = payload.get("runner") if isinstance(payload, dict) else None
        runner_id = runner.get("id") if isinstance(runner, dict) else None
        if type(runner_id) is not int or runner_id < 1:
            raise ObservationRefusal(
                "GITHUB_JITCONFIG_UNEXPECTED_SHAPE", f"runner {name} may be registered", uncertain=True
            )
        config = payload.get("encoded_jit_config")
        wrong = None
        if runner.get("name") != name:
            # The id may belong to another runner, so nothing is removed.
            raise ObservationRefusal(
                "GITHUB_JITCONFIG_UNEXPECTED_SHAPE", f"runner name; runner {name} may be registered", uncertain=True
            )
        if not _has_labels(runner.get("labels"), labels):
            wrong = "runner labels"
        elif not isinstance(config, str) or not _CONFIG.fullmatch(config):
            wrong = "encoded_jit_config"
        if wrong:
            self.remove_after(runner_id, ObservationRefusal("GITHUB_JITCONFIG_UNEXPECTED_SHAPE", wrong))
        return runner_id, config

    def delete(self, runner_id):
        """Delete one registration. ``True`` for a 204, ``False`` for a 404; anything else refuses."""
        try:
            self._transport.delete(f"{self._base}/{runner_id}", self._headers)
        except ObservationRefusal as refusal:
            if refusal.detail == "HTTP 404":
                return False
            raise _github(refusal) from None
        return True

    def read(self, runner_id):
        """Return one registration, or ``None`` when GitHub has none with this id."""
        try:
            body = self._transport.get(f"{self._base}/{runner_id}", self._headers)
        except ObservationRefusal as refusal:
            if refusal.detail == "HTTP 404":
                return None
            raise _github(refusal) from None
        return _registration(_decode_json(body, "GITHUB_INVALID_JSON"))

    def page(self, number):
        """Return ``(total, registrations)`` of one page of the runner list."""
        try:
            body = self._transport.get(f"{self._base}?per_page=100&page={number}", self._headers)
        except ObservationRefusal as refusal:
            raise _github(refusal) from None
        payload = _decode_json(body, "GITHUB_INVALID_JSON")
        records = payload.get("runners") if isinstance(payload, dict) else None
        total = payload.get("total_count") if isinstance(payload, dict) else None
        if not isinstance(records, list) or type(total) is not int:
            raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "runners")
        return total, [_registration(record) for record in records]

    def registrations(self):
        """Every registration of the repository, or a refusal."""
        listed = []
        for number in range(1, MAX_RUNNER_PAGES + 1):
            total, records = self.page(number)
            listed += records
            if len(listed) >= total:
                return listed
            if not records:
                break
        raise ObservationRefusal("GITHUB_RESPONSE_INCOMPLETE", "runners")

    def remove_after(self, runner_id, failure):
        """Remove the runner and raise ``failure``; say so when the removal fails too."""
        try:
            self.delete(runner_id)
        except Refusal as refusal:
            cause = " ".join(filter(None, (failure.reason, failure.detail)))
            answer = " ".join(filter(None, (refusal.reason, refusal.detail)))
            raise ObservationRefusal(
                "GITHUB_RUNNER_NOT_REMOVED", f"runner id {runner_id}: {answer}; after {cause}", uncertain=True
            ) from None
        raise failure


class SsmJitConfigStore:
    """Write one SecureString for each instance, and never replace one."""

    def __init__(self, config, account, client=None):
        self._config = config
        self._account = account
        self._client = client

    def connect(self):
        """Build the client, so that a setup failure refuses before a runner exists."""
        if self._client is not None:
            return
        aws = Aws(self._config)
        with _setup_failures():
            sdk = aws._client_config()
            self._client = aws._session().client("ssm", region_name=self._config.aws.region, config=sdk)

    def put(self, instance_id, value):
        if len(value) > ADVANCED_LIMIT:
            raise ProviderRefusal("GITHUB_JITCONFIG_TOO_LARGE", f"{len(value)} characters, limit {ADVANCED_LIMIT}")
        self.connect()
        try:
            response = self._client.put_parameter(
                Name=PARAMETER_PREFIX + instance_id,
                Value=value,
                Type="SecureString",
                Tier="Advanced" if len(value) > STANDARD_LIMIT else "Standard",
                Overwrite=False,
                Tags=[{
                    "Key": INSTANCE_TAG,
                    "Value": f"arn:aws:ec2:{self._config.aws.region}:{self._account}:instance/{instance_id}",
                }],
            )
        except Exception as error:  # noqa: BLE001 - reduced to a code; the message could quote the value
            refusal = _translate(error)
            raise ProviderRefusal(
                "GITHUB_JITCONFIG_STORE_FAILED", f"{refusal.reason} {refusal.detail}", refusal.uncertain
            ) from None
        if not isinstance(response, dict) or type(response.get("Version")) is not int:
            raise ProviderRefusal("GITHUB_JITCONFIG_STORE_FAILED", "unexpected answer", uncertain=True)

    def stale(self, before):
        """Return the instance ids whose config was written before the epoch time ``before``, oldest first.

        Only names that :meth:`put` writes are returned. No value is decrypted.
        """
        self.connect()
        request = {"Path": PARAMETER_PREFIX.rstrip("/"), "WithDecryption": False}
        found = []
        for _ in range(MAX_PARAMETER_PAGES):
            try:
                response = self._client.get_parameters_by_path(**request)
                for parameter in response["Parameters"]:
                    instance_id = parameter["Name"].removeprefix(PARAMETER_PREFIX)
                    written = parameter["LastModifiedDate"].timestamp()
                    if _INSTANCE_ID.fullmatch(instance_id) and written < before:
                        found.append((written, instance_id))
                token = response.get("NextToken")
            except Exception as error:  # noqa: BLE001 - reduced to a code; the message could quote a value
                raise _cleanup_failed(error) from None
            if not token:
                return [instance_id for _, instance_id in sorted(found)]
            request["NextToken"] = token
        raise ProviderRefusal("GITHUB_JITCONFIG_CLEANUP_FAILED", "incomplete listing")

    def delete(self, instance_id):
        """Delete the config of one instance. One that is already gone counts as deleted."""
        self.connect()
        try:
            self._client.delete_parameter(Name=PARAMETER_PREFIX + instance_id)
        except Exception as error:  # noqa: BLE001
            if type(error).__name__ != "ParameterNotFound":
                raise _cleanup_failed(error) from None


class RunnerProvisioner:
    """The controller's side of ``[github]``. ``transport``, ``client`` and ``environ`` are test seams."""

    def __init__(self, config, *, transport=None, client=None, environ=None):
        self._config = config
        self._transport = transport
        self._client = client
        self._environ = os.environ if environ is None else environ
        self._runners = None

    def prepare(self):
        """Refuse before a launch when no runner could be registered for it.

        It reads the runner token, lists the runners (which needs administrator access) and builds the
        SSM client. It does not prove that the store is permitted.
        """
        if self._runners is not None:
            return
        github = self._config.github
        try:
            token = _configured_token(github.runner_token_env, github.runner_token_file, self._environ)
        except ObservationRefusal as refusal:
            raise _github(refusal) from None
        try:
            queue = _configured_token(github.token_env, github.token_file, self._environ)
        except ObservationRefusal:
            queue = None
        if token == queue:
            raise ObservationRefusal("GITHUB_TOKEN_INVALID", "the runner token is the queue token")
        transport = self._transport or UrllibTransport(github.timeout_seconds, github.max_response_bytes)
        runners = GitHubRunners(github.repository, token, transport)
        runners.page(1)
        store = SsmJitConfigStore(self._config, None, self._client)
        store.connect()
        self._client = store._client
        self._runners = runners

    def provision(self, instance_id, account):
        """Register and store the runner of one instance; the caller calls this once for an instance."""
        self.prepare()
        store = SsmJitConfigStore(self._config, account, self._client)
        return provision_runner(instance_id, self._config.worker.labels, self._runners, store)


def provision_runner(instance_id, labels, runners, store):
    """Register the runner of ``instance_id``, store its config and return the runner id.

    When the store fails, the registration is removed. After an uncertain store failure the parameter may
    exist; its config then names a removed runner.
    """
    if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(instance_id):
        raise ObservationRefusal("GITHUB_INSTANCE_ID_INVALID")
    store.connect()
    runner_id, config = runners.create(f"ci-burst-{instance_id}", labels)
    try:
        store.put(instance_id, config)
    except Refusal as refusal:
        runners.remove_after(runner_id, refusal)
    except Exception as error:  # noqa: BLE001 - the registration must not outlive a failed store
        runners.remove_after(runner_id, ProviderRefusal("GITHUB_JITCONFIG_STORE_FAILED", type(error).__name__, True))
    return runner_id


def _cleanup_failed(error):
    refusal = _translate(error)
    return ProviderRefusal("GITHUB_JITCONFIG_CLEANUP_FAILED", f"{refusal.reason} {refusal.detail}", refusal.uncertain)


def _registration(record):
    """One runner record. ``uuid`` is the name, which holds the instance id; a busy runner is not ``offline``."""
    values = record if isinstance(record, dict) else {}
    runner_id, name, status, busy = (values.get(key) for key in ("id", "name", "status", "busy"))
    if (
        type(runner_id) is not int
        or runner_id < 1
        or not isinstance(name, str)
        or status not in ("online", "offline")
        or type(busy) is not bool
    ):
        raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "runner")
    return SimpleNamespace(id=runner_id, uuid=name, name=name, ephemeral=True, status="busy" if busy else status)


def _has_labels(records, labels):
    if not isinstance(records, list):
        return False
    names = [record.get("name") if isinstance(record, dict) else None for record in records]
    if not all(isinstance(name, str) for name in names):
        return False
    return {label.lower() for label in labels} <= {name.lower() for name in names}


def _github(refusal, uncertain=False):
    """The shared transport's refusal under its GitHub reason code."""
    return ObservationRefusal(refusal.reason.replace("FORGEJO_", "GITHUB_"), refusal.detail, uncertain)

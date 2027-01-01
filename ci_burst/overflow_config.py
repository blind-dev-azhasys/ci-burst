"""Configuration of the overflow of one Forgejo repository onto GitHub-hosted runners.

A separate file from the AWS deployment: nothing here needs AWS. See docs/overflow.md.
"""

import fnmatch
import math
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .config import (
    _DEPLOYMENT,
    _REPOSITORY,
    _fail,
    _https_url,
    _integer,
    _same_token_file,
    _string,
    _table,
    _token_source,
)
from .errors import ConfigRefusal

#: GitHub ends a hosted job after 360 minutes; the workflow needs a few of them around the Forgejo job.
MAX_JOB_MINUTES = 350
_WORKFLOW = re.compile(r"^[A-Za-z0-9._-]{1,100}\.ya?ml$")
_REF = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
#: A bare Forgejo label: no executor suffix, and none of the characters that split a label list.
_QUEUE_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_RUNS_ON = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
_IMAGE = re.compile(r"^(host|[a-z0-9][A-Za-z0-9._:/@-]{0,199})$")


@dataclass(frozen=True)
class ForgeConfig:
    base_url: str
    repository: str
    token_env: str | None
    token_file: Path | None
    #: The token that deletes the registrations of workers that never got their job; ``None``: no prune.
    cleanup_token_env: str | None
    cleanup_token_file: Path | None
    #: The key that seals one-job runner credentials for the worker; ``None``: the mirror holds a registration token.
    handover_key_env: str | None = None
    handover_key_file: Path | None = None
    timeout_seconds: int = 10
    max_response_bytes: int = 8_000_000


@dataclass(frozen=True)
class GitHubTarget:
    repository: str
    workflow: str
    ref: str
    token_env: str | None
    token_file: Path | None
    timeout_seconds: int = 20
    max_response_bytes: int = 8_000_000


@dataclass(frozen=True)
class Pool:
    """One size of GitHub runner and the Forgejo labels that it serves."""

    name: str
    labels: tuple
    runs_on: str
    image: str
    job_timeout_minutes: int
    minute_cost: float
    max_running: int
    #: Job-name patterns that may overflow; empty: every job with these labels.
    jobs: tuple = ()
    #: ``(name, value)`` pairs that every job of this pool gets, such as a public package registry.
    env: tuple = ()

    def admits(self, name):
        return not self.jobs or any(fnmatch.fnmatchcase(name, pattern) for pattern in self.jobs)

    @property
    def runner_labels(self):
        """The ``--labels`` value of the Forgejo runner of this pool."""
        kind = "host" if self.image == "host" else f"docker://{self.image}"
        return ",".join(f"{label}:{kind}" for label in self.labels)

    @property
    def workflow_timeout_minutes(self):
        """The GitHub job limit: the Forgejo job limit and time to set up and report."""
        return self.job_timeout_minutes + 10

    def cost(self, minutes):
        """Budget units, in standard Linux x64 minutes, of ``minutes`` on this runner."""
        return math.ceil(minutes * self.minute_cost)


@dataclass(frozen=True)
class Limits:
    max_running: int
    min_queue_wait_seconds: int
    monthly_minutes: int
    start_timeout_seconds: int
    max_dispatches_per_job: int
    #: GitHub limits how fast runs may be created; one pass a minute with 8 stays below 500 an hour.
    max_dispatches_per_pass: int = 8


@dataclass(frozen=True)
class OverflowConfig:
    deployment: str
    forgejo: ForgeConfig
    github: GitHubTarget
    limits: Limits
    pools: tuple
    database: Path

    def pool_for(self, job_labels, job_name=""):
        """The first pool, in file order, that offers every label of the job and admits its name, or ``None``."""
        wanted = set(job_labels)
        if not wanted:
            return None
        return next((p for p in self.pools if wanted <= set(p.labels) and p.admits(job_name)), None)


def load_overflow(path):
    """Load and validate an overflow configuration file, or raise ``ConfigRefusal``."""
    config_path = Path(path)
    try:
        raw = tomllib.loads(config_path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        raise ConfigRefusal("CONFIG_UNREADABLE", "configuration file is missing") from None
    except OSError as error:
        raise ConfigRefusal("CONFIG_UNREADABLE", type(error).__name__) from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        raise ConfigRefusal("CONFIG_INVALID", "the file is not valid UTF-8 TOML") from None
    _table(raw, "config", ("deployment", "forgejo", "github", "limits", "pool", "state"))
    deployment = _string(raw, "deployment", "config", pattern=_DEPLOYMENT, pattern_name="a tag-safe name")
    state = _table(raw.get("state", {}), "state", ("database",))
    database = Path(_string(state, "database", "state"))
    if not database.is_absolute():
        database = config_path.parent / database
    limits = _limits(raw.get("limits", {}))
    return OverflowConfig(
        deployment=deployment,
        forgejo=_forge(raw.get("forgejo", {}), config_path),
        github=_github(raw.get("github", {}), config_path),
        limits=limits,
        pools=_pools(raw.get("pool"), limits),
        database=database,
    )


def _forge(value, config_path):
    table = _table(
        value,
        "forgejo",
        ("base_url", "repository", "token_env", "token_file", "cleanup_token_env", "cleanup_token_file",
         "timeout_seconds", "max_response_bytes", "handover_key_env", "handover_key_file"),
    )
    token_env, token_file = _token_source(table, "forgejo", config_path)
    cleanup = {key.removeprefix("cleanup_"): value for key, value in table.items() if key.startswith("cleanup_")}
    cleanup_env, cleanup_file = (None, None)
    if cleanup:
        cleanup_env, cleanup_file = _token_source(cleanup, "forgejo.cleanup", config_path)
        if (cleanup_env is not None and cleanup_env == token_env) or (
            cleanup_file is not None and token_file is not None and _same_token_file(cleanup_file, token_file)
        ):
            _fail("forgejo.cleanup_token", "must differ from the queue token")
    handover = {f"token_{key.rsplit('_', 1)[1]}": value for key, value in table.items()
                if key.startswith("handover_key_")}
    handover_env, handover_file = (None, None)
    if handover:
        handover_env, handover_file = _token_source(handover, "forgejo.handover_key", config_path)
        if not cleanup:
            _fail("forgejo.handover_key", "needs cleanup_token_env or cleanup_token_file, which registers runners")
    return ForgeConfig(
        base_url=_https_url(table, "forgejo"),
        repository=_string(table, "repository", "forgejo", pattern=_REPOSITORY, pattern_name="owner/name"),
        token_env=token_env,
        token_file=token_file,
        cleanup_token_env=cleanup_env,
        cleanup_token_file=cleanup_file,
        handover_key_env=handover_env,
        handover_key_file=handover_file,
        timeout_seconds=_integer(table, "timeout_seconds", "forgejo", minimum=1, maximum=60, required=False) or 10,
        max_response_bytes=_integer(
            table, "max_response_bytes", "forgejo", minimum=1024, maximum=64_000_000, required=False
        )
        or 8_000_000,
    )


def _github(value, config_path):
    table = _table(value, "github", ("repository", "workflow", "ref", "token_env", "token_file"))
    token_env, token_file = _token_source(table, "github", config_path)
    return GitHubTarget(
        repository=_string(table, "repository", "github", pattern=_REPOSITORY, pattern_name="owner/name"),
        workflow=_string(table, "workflow", "github", pattern=_WORKFLOW, pattern_name="a workflow file name"),
        ref=_string(table, "ref", "github", pattern=_REF, pattern_name="a branch name"),
        token_env=token_env,
        token_file=token_file,
    )


def _limits(value):
    table = _table(
        value,
        "limits",
        ("max_running", "min_queue_wait_seconds", "monthly_minutes", "start_timeout_seconds",
         "max_dispatches_per_job", "max_dispatches_per_pass"),
    )

    def optional(key, default, minimum, maximum):
        found = _integer(table, key, "limits", minimum=minimum, maximum=maximum, required=False)
        return default if found is None else found

    return Limits(
        max_running=optional("max_running", 4, 1, 500),
        min_queue_wait_seconds=optional("min_queue_wait_seconds", 120, 0, 86_400),
        monthly_minutes=_integer(table, "monthly_minutes", "limits", minimum=1, maximum=100_000_000),
        start_timeout_seconds=optional("start_timeout_seconds", 600, 60, 86_400),
        max_dispatches_per_job=optional("max_dispatches_per_job", 2, 1, 10),
        max_dispatches_per_pass=optional("max_dispatches_per_pass", 8, 1, 60),
    )


def _pools(value, limits):
    if not isinstance(value, list) or not value:
        _fail("pool", "needs at least one [[pool]] table")
    pools = []
    for index, raw in enumerate(value):
        where = f"pool[{index}]"
        table = _table(
            raw, where, ("name", "labels", "runs_on", "image", "job_timeout_minutes", "minute_cost", "max_running", "jobs", "env",
                         "expose_registration_token")
        )
        labels = table.get("labels")
        if (
            not isinstance(labels, list)
            or not labels
            or not all(isinstance(label, str) and _QUEUE_LABEL.fullmatch(label) for label in labels)
            or len(set(labels)) != len(labels)
        ):
            _fail(f"{where}.labels", "must be a non-empty array of unique bare labels, such as \"docker\"")
        jobs = table.get("jobs", [])
        if not isinstance(jobs, list) or not all(isinstance(j, str) and 0 < len(j) <= 200 for j in jobs):
            _fail(f"{where}.jobs", "must be an array of job-name patterns")
        if "jobs" in table and not jobs:
            _fail(f"{where}.jobs", "an empty array would admit every job; remove the key to mean that")
        env = table.get("env", {})
        if not isinstance(env, dict) or not all(
            _ENV.fullmatch(k) and isinstance(v, str) and len(v) <= 500 for k, v in env.items()
        ):
            _fail(f"{where}.env", "must be a table of environment variables with string values; never a secret")
        expose = table.get("expose_registration_token", False)
        if type(expose) is not bool or (table.get("image") == "host") != expose:
            _fail(f"{where}.expose_registration_token",
                  "must be true exactly when image is \"host\": a host job can read the registration token")
        cost = table.get("minute_cost", 1)
        if type(cost) not in (int, float) or not 0.1 <= cost <= 1000:
            _fail(f"{where}.minute_cost", "must be a number from 0.1 to 1000")
        timeout = _integer(table, "job_timeout_minutes", where, minimum=1, maximum=MAX_JOB_MINUTES, required=False)
        running = _integer(table, "max_running", where, minimum=1, maximum=500, required=False)
        pools.append(
            Pool(
                name=_string(table, "name", where, pattern=_NAME, pattern_name="a lower-case name"),
                labels=tuple(labels),
                runs_on=_string(table, "runs_on", where, pattern=_RUNS_ON, pattern_name="a GitHub runner label"),
                image=_string(table, "image", where, pattern=_IMAGE, pattern_name="\"host\" or a container image"),
                job_timeout_minutes=timeout or 60,
                minute_cost=float(cost),
                max_running=running or limits.max_running,
                jobs=tuple(jobs),
                env=tuple(sorted(env.items())),
            )
        )
    if len({pool.name for pool in pools}) != len(pools):
        _fail("pool.name", "must be unique")
    largest = max(pool.cost(pool.workflow_timeout_minutes) for pool in pools)
    if largest > limits.monthly_minutes:
        _fail("limits.monthly_minutes", f"is smaller than one job can cost ({largest}); nothing could start")
    return tuple(pools)

import contextlib
import io
import json
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from support import Clock, FakeAws, instance, quote, write_config

from ci_burst.config import load
from ci_burst.controller import Controller
from ci_burst.errors import ConfigRefusal, ObservationRefusal, ProviderRefusal
from ci_burst.export import _config_snapshot
from ci_burst.github import API, MAX_RUNS, ConfiguredGitHubObserver, GitHubObserver, main
from ci_burst.github_jitconfig import PARAMETER_PREFIX, GitHubRunners, RunnerProvisioner, SsmJitConfigStore
from ci_burst.ledger import Ledger
from ci_burst.registration_prune import prune

LABELS = ["self-hosted", "Linux", "burst"]


def job(job_id, status="queued", labels=("self-hosted", "burst")):
    return {"id": job_id, "run_attempt": 1, "status": status, "labels": list(labels)}


class FakeTransport:
    def __init__(self, queued=(), in_progress=(), jobs=None, total=None):
        self.runs = {"queued": list(queued), "in_progress": list(in_progress)}
        self.jobs = jobs or {}
        self.total = total
        self.urls = []

    def get(self, url, headers):
        self.urls.append(url)
        assert url.startswith(f"{API}/repos/example/repo/actions/runs")
        if "/jobs?" in url:
            key, records = "jobs", self.jobs[int(url.split("/runs/")[1].split("/")[0])]
        else:
            key = "workflow_runs"
            records = [{"id": run} for run in self.runs[url.split("status=")[1].split("&")[0]]]
        total = len(records) if self.total is None else self.total
        return json.dumps({"total_count": total, key: records}).encode()


def github_config(directory, *, live=False, extra=""):
    if live:
        extra = 'qualification = "live-verified"\nrunner_token_env = "GHR"'
    path = Path(write_config(directory))
    text = path.read_text()
    start = text.index("[forgejo]")
    end = text.index("\n[", start + 1)
    table = f'[github]\nrepository = "example/repo"\ntoken_env = "GH"\n{extra}\n'
    path.write_text(text[:start] + table + text[end:])
    return path


def observe(transport):
    return GitHubObserver("example/repo", LABELS, "synthetic_token", transport).observe()


class GitHubObserverTests(unittest.TestCase):
    def refusal(self, transport):
        with self.assertRaises(ObservationRefusal) as caught:
            observe(transport)
        return caught.exception.reason

    def test_queued_jobs_with_supported_labels_are_demand(self):
        transport = FakeTransport(queued=[1], in_progress=[2], jobs={
            1: [job(10), job(11, labels=["ubuntu-latest"]), job(12, "waiting")],
            2: [job(20), job(21, "in_progress"), job(22, "completed"), job(23, labels=[])],
        })
        result = observe(transport)
        self.assertEqual([attempt.job_id for attempt in result.attempts], [10, 20])
        self.assertEqual((result.seen, result.blocked, result.assigned, result.incompatible, result.running),
                         (7, 1, 2, 2, 1))

    def test_one_deployment_per_size_counts_only_its_own_jobs(self):
        transport = FakeTransport(queued=[1], jobs={1: [
            job(10, labels=["burst-small"]), job(11, labels=["burst-large"]), job(12, labels=["Burst-Large"]),
        ]})
        for label, expected in (("burst-small", [10]), ("burst-large", [11, 12])):
            with self.subTest(label=label):
                result = GitHubObserver("example/repo", (label,), "synthetic_token", transport).observe()
                self.assertEqual([attempt.job_id for attempt in result.attempts], expected)
                self.assertEqual(result.incompatible, 3 - len(expected))

    def test_a_run_in_both_lists_is_read_once(self):
        transport = FakeTransport(queued=[1], in_progress=[1], jobs={1: [job(10)]})
        self.assertEqual(observe(transport).demand, 1)
        self.assertEqual(len(transport.urls), 3)

    def test_no_unfinished_run_is_an_empty_queue(self):
        self.assertEqual(observe(FakeTransport()).status, "empty")

    def test_it_refuses_what_it_cannot_read_completely(self):
        self.assertEqual(self.refusal(FakeTransport(queued=[1], total=101)), "GITHUB_RESPONSE_INCOMPLETE")
        self.assertEqual(self.refusal(FakeTransport(queued=range(MAX_RUNS + 1))), "GITHUB_TOO_MANY_RUNS")
        self.assertEqual(self.refusal(FakeTransport(queued=[1], jobs={1: [job(1, "new")]})),
                         "GITHUB_UNKNOWN_STATUS")
        self.assertEqual(self.refusal(FakeTransport(queued=[1], jobs={1: [{"id": 1}]})),
                         "GITHUB_UNEXPECTED_SHAPE")

    def test_a_transport_refusal_has_a_github_reason(self):
        class Down:
            def get(self, url, headers):
                raise ObservationRefusal("FORGEJO_UNAVAILABLE", "URLError")

        self.assertEqual(self.refusal(Down()), "GITHUB_UNAVAILABLE")

    def test_the_command_never_prints_the_token(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--repository", "example/repo", "--label", "burst"],
                        environ={"GITHUB_TOKEN": "bad token"}, transport=FakeTransport())
        self.assertEqual(code, 2)
        self.assertNotIn("bad token", out.getvalue() + err.getvalue())


class GitHubControllerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = github_config(directory.name)
        self.config = load(self.path)

    def test_plan_counts_github_demand_and_launches_nothing(self):
        labels = list(self.config.worker.labels)
        transport = FakeTransport(queued=[1], jobs={1: [job(10, labels=labels)]})
        observer = ConfiguredGitHubObserver(self.config, transport, {"GH": "synthetic_token"})
        clock = Clock()
        aws = FakeAws(spot_quote=quote(clock=clock))
        result = Controller(self.config, observer=observer, aws=aws, clock=clock).plan()
        self.assertEqual(result["observation"]["demand_attempts"], ["10-1"])
        self.assertEqual(result["decision"], "would_launch", result)
        self.assertEqual(aws.run_count, 0)

    def test_the_configuration_history_accepts_a_github_file(self):
        snapshot = _config_snapshot(self.config)
        self.assertEqual(len(snapshot["other_settings_sha256"]), 64)

    def test_apply_refuses(self):
        with self.assertRaises(ConfigRefusal) as caught:
            Controller(self.config, aws=FakeAws()).apply()
        self.assertEqual(caught.exception.reason, "GITHUB_CONTRACT_UNQUALIFIED")

    def test_both_forges_are_refused(self):
        self.path.write_text(self.path.read_text() + "\n[forgejo]\n")
        with self.assertRaises(ConfigRefusal):
            load(self.path)


class FakeProvisioner:
    def __init__(self, unready=None, failure=None):
        self.unready, self.failure = unready, failure
        self.calls = []

    def prepare(self):
        if self.unready:
            raise self.unready

    def provision(self, instance_id, account):
        self.calls.append((instance_id, account))
        if self.failure:
            raise self.failure


class GitHubApplyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.config = load(github_config(self.directory, live=True))
        self.clock = Clock()
        self.aws = FakeAws(spot_quote=quote(clock=self.clock))

    def apply(self, provisioner):
        labels = list(self.config.worker.labels)
        transport = FakeTransport(queued=[1], jobs={1: [job(10, labels=labels)]})
        observer = ConfiguredGitHubObserver(self.config, transport, {"GH": "synthetic_token"})
        return Controller(
            self.config, observer=observer, aws=self.aws, clock=self.clock, provisioner=provisioner
        ).apply()

    def row(self):
        ledger = Ledger(self.config.state.database, clock=self.clock).connect()
        self.addCleanup(ledger.close)
        (operation,) = ledger.operations()
        return operation

    def test_one_launch_gets_one_config_and_later_passes_give_none(self):
        provisioner = FakeProvisioner()
        result = self.apply(provisioner)
        self.assertEqual(result["decision"], "launched", result)
        self.assertNotIn("fleet", result)
        instance_id = result["instance_id"]
        self.aws.instances_result = [
            instance(instance_id, operation=self.row().id, expires_at=self.clock.now + 3600)
        ]
        self.apply(provisioner)
        self.assertEqual(provisioner.calls, [(instance_id, self.aws.account)])

    def test_a_failed_config_keeps_the_instance_and_is_not_retried(self):
        for failure in (ProviderRefusal("GITHUB_JITCONFIG_STORE_FAILED", "x", True), RuntimeError("boom")):
            with self.subTest(failure=type(failure).__name__):
                self.setUp()
                provisioner = FakeProvisioner(failure=failure)
                result = self.apply(provisioner)
                self.assertEqual(result["decision"], "launch_failed", result)
                self.assertEqual(result["reasons"], ["github_runner_not_provisioned"])
                operation = self.row()
                self.assertEqual((operation.state, operation.instance_id), ("starting", result["instance_id"]))
                self.aws.instances_result = [
                    instance(operation.instance_id, operation=operation.id, expires_at=self.clock.now + 3600)
                ]
                self.apply(provisioner)
                self.assertEqual(len(provisioner.calls), 1)
                self.assertEqual(self.aws.run_count, 1)
                self.assertEqual(self.aws.terminated, [])

    def test_no_launch_when_no_runner_could_be_registered(self):
        result = self.apply(FakeProvisioner(unready=ObservationRefusal("GITHUB_UNEXPECTED_STATUS", "HTTP 403")))
        self.assertEqual((result["decision"], self.aws.run_count), ("refused", 0), result)
        self.assertIn("github_runner_unready", result["reasons"])

    def test_a_resumed_intent_gets_one_config_or_is_not_sent(self):
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "Timeout", uncertain=True)
        provisioner = FakeProvisioner()
        self.assertEqual(self.apply(provisioner)["decision"], "uncertain")
        self.assertEqual(provisioner.calls, [])
        self.aws.run_error = None
        sent = len(self.aws.mutations())
        unready = FakeProvisioner(unready=ObservationRefusal("GITHUB_UNAVAILABLE"))
        self.assertEqual(self.apply(unready)["reasons"], ["github_runner_unready"])
        self.assertEqual(len(self.aws.mutations()), sent)
        result = self.apply(provisioner)
        self.assertEqual(result["decision"], "resumed", result)
        self.assertEqual(provisioner.calls, [(result["instance_id"], self.aws.account)])

    def test_an_instance_known_only_from_the_inventory_gets_no_config(self):
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "Timeout", uncertain=True)
        provisioner = FakeProvisioner()
        self.apply(provisioner)
        self.aws.run_error = None
        self.aws.instances_result = [
            instance(operation=self.row().id, expires_at=self.clock.now + 3600)
        ]
        self.apply(provisioner)
        self.assertEqual(provisioner.calls, [])


class RunnerProvisionerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = load(github_config(directory.name, live=True))

    def test_it_refuses_the_queue_token_and_a_token_without_access(self):
        transport = RunnerApi()
        with self.assertRaises(ObservationRefusal):
            RunnerProvisioner(self.config, transport=transport, client=object(),
                              environ={"GH": "same", "GHR": "same"}).prepare()
        self.assertEqual(transport.calls, [])
        transport.error = ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 403")
        with self.assertRaises(ObservationRefusal) as caught:
            RunnerProvisioner(self.config, transport=transport, client=object(),
                              environ={"GH": "queue", "GHR": "writer"}).prepare()
        self.assertEqual(caught.exception.reason, "GITHUB_UNEXPECTED_STATUS")
        with self.assertRaises(ObservationRefusal) as caught:
            RunnerProvisioner(self.config, transport=transport, client=object(), environ={}).prepare()
        self.assertEqual(caught.exception.reason, "GITHUB_TOKEN_MISSING")


class RunnerApi:
    """A fake of the runner list, read and delete."""

    def __init__(self, runners=()):
        self.records = {record["id"]: record for record in runners}
        self.error = None
        self.calls = []

    def get(self, url, headers):
        self.calls.append(("get", url))
        if self.error:
            raise self.error
        if "?" in url:
            return json.dumps({"total_count": len(self.records), "runners": list(self.records.values())}).encode()
        return json.dumps(self.records[int(url.rsplit("/", 1)[1])]).encode()

    def delete(self, url, headers):
        self.calls.append(("delete", url))
        del self.records[int(url.rsplit("/", 1)[1])]


def runner(runner_id, name, status="offline", busy=False):
    return {"id": runner_id, "name": name, "status": status, "busy": busy}


class ParameterStore:
    def __init__(self, ages=(), error=None):
        self.ages = dict(ages)
        self.error = error
        self.deleted = []

    def stale(self, before):
        if self.error:
            raise self.error
        return sorted((name for name, written in self.ages.items() if written < before), key=self.ages.get)

    def delete(self, instance_id):
        self.deleted.append(instance_id)
        del self.ages[instance_id]


class SsmListing:
    """Two pages, one foreign name, and a delete that finds nothing."""

    def __init__(self):
        self.requests = []

    def get_parameters_by_path(self, **request):
        self.requests.append(request)
        written = datetime.fromtimestamp(100 if "NextToken" in request else 200, timezone.utc)
        if "NextToken" in request:
            return {"Parameters": [{"Name": PARAMETER_PREFIX + "i-0123456789abcdef1", "LastModifiedDate": written}]}
        return {
            "Parameters": [
                {"Name": PARAMETER_PREFIX + "i-0123456789abcdef0", "LastModifiedDate": written},
                {"Name": PARAMETER_PREFIX + "someone-elses", "LastModifiedDate": written},
            ],
            "NextToken": "more",
        }

    def delete_parameter(self, **request):
        raise type("ParameterNotFound", (Exception,), {})()


class SsmCleanupTests(unittest.TestCase):
    def test_every_page_is_read_oldest_first_without_decryption(self):
        client = SsmListing()
        store = SsmJitConfigStore(None, None, client)
        self.assertEqual(store.stale(1000), ["i-0123456789abcdef1", "i-0123456789abcdef0"])
        self.assertEqual(store.stale(200), ["i-0123456789abcdef1"])
        self.assertTrue(all(request["WithDecryption"] is False for request in client.requests))
        store.delete("i-0123456789abcdef0")


class LifetimeTests(unittest.TestCase):
    def config(self, seconds, *, github):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = github_config(directory.name, live=True) if github else Path(write_config(directory.name))
        text, count = re.subn(r"max_lifetime_seconds = \d+", f"max_lifetime_seconds = {seconds}", path.read_text())
        self.assertEqual(count, 1)
        path.write_text(text)
        return load(path)

    def test_only_a_github_deployment_may_run_longer_than_an_hour(self):
        for seconds in (3600, 21600):
            self.config(seconds, github=True).require_worker_lifetime()
        for seconds, github in ((3599, True), (21601, True), (7200, False)):
            with self.subTest(seconds=seconds, github=github), self.assertRaises(ConfigRefusal):
                self.config(seconds, github=github).require_worker_lifetime()

    def test_the_prune_waits_for_the_configured_lifetime(self):
        self.assertEqual(self.config(7200, github=True).worker_lifetime_seconds, 7200)
        self.assertEqual(self.config(600, github=True).worker_lifetime_seconds, 3600)
        self.assertEqual(self.config(7200, github=False).worker_lifetime_seconds, 3600)


class GitHubPruneTests(unittest.TestCase):
    def prune_config(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = github_config(directory.name, live=True)
        with path.open("a") as handle:
            handle.write('\n[registration_cleanup]\ntoken_env = "GHP"\n')
        return load(path)

    def test_configs_older_than_a_worker_are_deleted_only_on_apply(self):
        config = self.prune_config()
        client = GitHubRunners("example/repo", "synthetic_token", RunnerApi([]))
        clock = Clock()
        old, new = "i-0123456789abcdef0", "i-0123456789abcdef1"
        store = ParameterStore({old: clock() - 3600 - 601, new: clock()})
        report = prune(config, clock=clock, client=client, store=store)
        self.assertEqual((report["parameters"]["would_delete"], store.deleted), ([old], []))
        report = prune(config, apply=True, clock=clock, client=client, store=store)
        self.assertEqual((report["parameters"]["deleted"], store.deleted), ([old], [old]))
        self.assertEqual(report["decision"], "pruned")

    def test_a_refused_parameter_listing_is_reported_as_a_failed_prune(self):
        client = GitHubRunners("example/repo", "synthetic_token", RunnerApi([]))
        store = ParameterStore(error=ProviderRefusal("GITHUB_JITCONFIG_CLEANUP_FAILED", "AccessDenied"))
        report = prune(self.prune_config(), apply=True, clock=Clock(), client=client, store=store)
        self.assertEqual(report["decision"], "prune_failed")
        self.assertEqual(report["failed"]["parameters"]["reason"], "GITHUB_JITCONFIG_CLEANUP_FAILED")

    def test_only_stale_runners_of_this_fleet_are_deleted(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = github_config(directory.name, live=True)
        with path.open("a") as handle:
            handle.write('\n[registration_cleanup]\ntoken_env = "GHP"\n')
        config = load(path)
        api = RunnerApi([
            runner(1, "ci-burst-i-0123456789abcdef0"),
            runner(2, "ci-burst-i-0123456789abcdef1", "online"),
            runner(3, "ci-burst-i-0123456789abcdef2", busy=True),
            runner(4, "my-own-runner"),
            runner(5, "burst-host"),
        ])
        client = GitHubRunners("example/repo", "synthetic_token", api)
        clock = Clock()
        store = ParameterStore()
        self.assertEqual(prune(config, apply=True, clock=clock, client=client, store=store)["deleted"], [])
        clock.advance(3600 + 600)
        self.assertEqual(prune(config, apply=True, clock=clock, client=client, store=store)["deleted"], [1])
        self.assertEqual(sorted(api.records), [2, 3, 4, 5])


class GitHubConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name

    def test_the_runner_token_is_separate_and_required_for_apply(self):
        for extra in (
            'qualification = "live-verified"',
            'runner_token_env = "GH"',
            'runner_token_env = "GHR"\nrunner_token_file = "x"',
            'qualification = "yes"',
        ):
            with self.subTest(extra=extra), self.assertRaises(ConfigRefusal):
                load(github_config(self.directory, extra=extra))

    def test_a_file_without_the_new_keys_keeps_its_digest(self):
        plain = _config_snapshot(load(github_config(self.directory)))["other_settings_sha256"]
        explicit = load(github_config(self.directory, extra='qualification = "fixtures-only"'))
        self.assertEqual(_config_snapshot(explicit)["other_settings_sha256"], plain)
        live = load(github_config(self.directory, live=True))
        self.assertNotEqual(_config_snapshot(live)["other_settings_sha256"], plain)


if __name__ == "__main__":
    unittest.main()

import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from ci_burst.errors import ConfigRefusal, ObservationRefusal, ProviderRefusal, StateRefusal
from ci_burst.forgejo import Attempt, Observation, Registration
from ci_burst.overflow import LOST_AFTER_SECONDS, Overflow, _single_writer, month_of
from ci_burst.overflow_config import load_overflow
from ci_burst.overflow_github import GitHubActions

CONFIG = """
deployment = "example-overflow"
[forgejo]
base_url = "https://forge.example.test"
repository = "example/app"
token_env = "QUEUE_TOKEN"
cleanup_token_env = "CLEANUP_TOKEN"
[github]
repository = "example/app-mirror"
workflow = "ci-burst-overflow.yml"
ref = "main"
token_env = "GITHUB_DISPATCH_TOKEN"
[limits]
max_running = {max_running}
min_queue_wait_seconds = {wait}
monthly_minutes = {minutes}
[[pool]]
name = "standard"
labels = ["docker", "lint"]
runs_on = "ubuntu-latest"
image = "docker.io/library/node:24-trixie"
job_timeout_minutes = 50
[[pool]]
name = "large"
labels = ["docker", "large"]
runs_on = "big-16"
image = "host"
expose_registration_token = true
job_timeout_minutes = 110
minute_cost = 7
max_running = 1
[state]
database = "state/overflow.db"
"""


def config(directory, *, max_running=4, wait=0, minutes=10_000, text=None):
    path = Path(directory) / "overflow.toml"
    path.write_text(text or CONFIG.format(max_running=max_running, wait=wait, minutes=minutes))
    return load_overflow(path)


def job(number, *labels):
    return Attempt(f"handle-{number}", number, 1, "waiting", labels or ("docker",), ())


class Queue:
    def __init__(self, *jobs):
        self.jobs = list(jobs)
        self.refusal = None
        self.listed = ()

    def observe(self):
        if self.refusal:
            raise self.refusal
        return Observation("test", tuple(self.jobs), len(self.jobs), 0, 0, 0, 0)

    def registrations(self):
        return self.listed


class Actions:
    """The runs that GitHub would hold."""

    def __init__(self):
        self.started = []
        self.listed = {}
        self.cancelled = []
        self.fail_dispatch = None
        self.fail_runs = None
        self.private_refusal = None
        self.billed = 3
        self.complete = True
        self.older = {}

    def require_private_repository(self):
        if self.private_refusal:
            raise self.private_refusal

    def dispatch(self, inputs):
        if self.fail_dispatch:
            raise self.fail_dispatch
        self.started.append(inputs)
        self.add(inputs["key"])

    def add(self, key, status="queued", conclusion=None):
        number = self.listed.get(key, {}).get("id", len(self.listed) + 1)
        self.listed[key] = {"id": number, "display_title": f"ci-burst {key}", "status": status,
                            "conclusion": conclusion}

    def runs(self, since, until=None):
        if self.fail_runs:
            raise self.fail_runs
        return list(self.listed.values()), self.complete

    def run(self, run_id):
        return self.older.get(run_id)

    def minutes(self, run_id):
        return self.billed

    def cancel(self, run_id):
        self.cancelled.append(run_id)


class OverflowTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.now = datetime(2027, 3, 10, tzinfo=timezone.utc).timestamp()
        self.queue = Queue()
        self.actions = Actions()
        self.keys = 0

    def overflow(self, **settings):
        def key():
            self.keys += 1
            return f"key{self.keys}"

        return Overflow(config(self.directory, **settings), observer=self.queue, github=self.actions,
                        clock=lambda: self.now, new_key=key, environ={})

    def test_a_waiting_job_is_dispatched_once_to_the_first_pool_that_fits(self):
        self.queue.jobs = [job(1), job(2, "large", "docker"), job(3, "gpu")]
        overflow = self.overflow()
        result = overflow.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual([(run["pool"]) for run in result["dispatched"]], ["standard", "large"])
        self.assertEqual(result["held"], {"no_pool_admits_it": 1})
        first, second = self.actions.started
        self.assertEqual(first["handle"], "handle-1")
        self.assertEqual(first["labels"], "docker:docker://docker.io/library/node:24-trixie,"
                                          "lint:docker://docker.io/library/node:24-trixie")
        self.assertEqual((second["runs_on"], second["labels"]), ("big-16", "docker:host,large:host"))
        self.assertEqual(first["job_env"], "{}")
        self.assertEqual((second["job_timeout_minutes"], second["workflow_timeout_minutes"]), ("110", "120"))
        self.assertEqual(result["budget"]["used_and_reserved_minutes"], 60 + 120 * 7)
        again = overflow.apply()
        self.assertEqual(again["decision"], "idle")
        self.assertEqual(again["held"]["already_dispatched"], 2)
        self.assertEqual(len(self.actions.started), 2)

    def test_a_pool_with_job_patterns_admits_only_those_names(self):
        text = CONFIG.format(max_running=4, wait=0, minutes=10_000).replace(
            'name = "standard"', 'name = "standard"\njobs = ["typecheck*", "schema"]'
        )
        self.queue.jobs = [
            Attempt("handle-1", 1, 1, "waiting", ("lint",), (), "typecheck (web)"),
            Attempt("handle-2", 2, 1, "waiting", ("lint",), (), "publish"),
        ]
        overflow = Overflow(config(self.directory, text=text), observer=self.queue, github=self.actions,
                            clock=lambda: self.now, environ={})
        result = overflow.apply()
        self.assertEqual([run["handle"] for run in result["dispatched"]], ["handle-1"])
        self.assertEqual(result["held"], {"no_pool_admits_it": 1})
        path = Path(self.directory) / "overflow.prom"
        overflow.write_metrics(path)
        self.assertIn('ci_burst_overflow_open_runs{deployment="example-overflow",pool="standard"} 1', path.read_text())

    def test_plan_sends_nothing(self):
        self.queue.jobs = [job(1)]
        result = self.overflow().plan()
        self.assertEqual(result["decision"], "would_launch")
        self.assertEqual(self.actions.started, [])
        self.assertEqual(result["budget"]["used_and_reserved_minutes"], 0)

    def test_the_forge_runners_get_the_job_first(self):
        self.queue.jobs = [job(1)]
        overflow = self.overflow(wait=120)
        self.assertEqual(overflow.apply()["held"], {"waiting_for_the_forge_runners": 1})
        self.now += 120
        self.assertEqual(overflow.apply()["decision"], "launched")

    def test_running_limits_hold_the_rest_oldest_first(self):
        self.queue.jobs = [job(1)]
        overflow = self.overflow(max_running=2)
        overflow.plan()  # first sight of job 1
        self.now += 60
        self.queue.jobs = [job(3), job(2), job(1)]
        result = overflow.apply()
        self.assertEqual([run["handle"] for run in result["dispatched"]], ["handle-1", "handle-2"])
        self.assertEqual(result["held"], {"max_running_reached": 1})

    def test_the_pool_limit_holds_only_its_pool(self):
        self.queue.jobs = [job(1, "large"), job(2, "large"), job(3)]
        result = self.overflow().apply()
        self.assertEqual([run["handle"] for run in result["dispatched"]], ["handle-1", "handle-3"])

    def test_the_monthly_budget_counts_reservations_then_billed_minutes(self):
        self.queue.jobs = [job(1), job(2)]
        overflow = self.overflow(minutes=840)
        self.assertEqual(overflow.apply()["budget"]["used_and_reserved_minutes"], 120)
        self.queue.jobs = [job(3, "large")]
        self.assertEqual(overflow.apply()["held"], {"monthly_budget_reached": 1})
        for key in ("key1", "key2"):
            self.actions.add(key, "completed", "success")
        result = overflow.apply()
        self.assertEqual((result["decision"], result["held"]), ("idle", {"monthly_budget_reached": 1}))
        self.assertEqual(result["budget"]["used_and_reserved_minutes"], 6)

    def test_a_new_month_starts_a_new_budget(self):
        self.queue.jobs = [job(1)]
        overflow = self.overflow(minutes=840)
        overflow.apply()
        self.now += 31 * 86_400
        self.queue.jobs = [job(2, "large")]
        self.actions.add("key1", "completed", "success")
        self.assertEqual(overflow.apply()["decision"], "launched")

    def test_a_job_that_still_waits_after_its_run_gets_a_bounded_number_of_workers(self):
        self.queue.jobs = [job(1)]
        overflow = self.overflow()
        overflow.apply()
        self.actions.add("key1", "completed", "failure")
        self.assertEqual(overflow.apply()["decision"], "launched")
        self.actions.add("key2", "completed", "failure")
        self.assertEqual(overflow.apply()["held"], {"dispatch_limit_reached": 1})

    def test_a_definite_rejection_releases_the_reservation(self):
        self.queue.jobs = [job(1), job(2)]
        self.actions.fail_dispatch = ProviderRefusal("GITHUB_UNEXPECTED_STATUS", "HTTP 422")
        overflow = self.overflow()
        result = overflow.apply()
        self.assertEqual(result["decision"], "launch_failed")
        self.assertEqual(len(result["refusals"]), 1, "one refusal ends the pass")
        self.assertEqual(result["budget"]["used_and_reserved_minutes"], 0)
        self.assertEqual(overflow.ledger.attempts("handle-1"), (0, 0))

    def test_an_uncertain_dispatch_is_not_sent_twice_and_is_settled_when_its_run_shows(self):
        self.queue.jobs = [job(1)]
        self.actions.fail_dispatch = ProviderRefusal("GITHUB_UNAVAILABLE", "TimeoutError", uncertain=True)
        overflow = self.overflow()
        self.assertEqual(overflow.apply()["decision"], "launch_failed")
        self.actions.fail_dispatch = None
        self.assertEqual(overflow.apply()["held"], {"already_dispatched": 1})
        self.actions.add("key1", "in_progress")
        overflow.apply()
        self.assertEqual(overflow.status()["open_runs"][0]["state"], "running")

    def test_a_dispatch_without_a_run_is_lost_and_keeps_its_reservation(self):
        self.queue.jobs = [job(1)]
        self.actions.fail_dispatch = ProviderRefusal("GITHUB_UNAVAILABLE", "TimeoutError", uncertain=True)
        overflow = self.overflow()
        overflow.apply()
        self.actions.fail_dispatch = None
        self.now += LOST_AFTER_SECONDS
        result = overflow.apply()
        self.assertEqual(result["reconciled"], [{"key": "key1", "state": "lost"}])
        self.assertEqual([run["key"] for run in result["dispatched"]], ["key2"])
        self.assertEqual(result["budget"]["used_and_reserved_minutes"], 120)
        # A lost run that shows up later is settled like any other.
        self.actions.add("key1", "completed", "success")
        self.assertEqual(overflow.apply()["budget"]["used_and_reserved_minutes"], 63)

    def test_a_queued_run_is_cancelled_when_a_forge_runner_took_its_job(self):
        self.queue.jobs = [job(1)]
        overflow = self.overflow()
        overflow.apply()
        self.queue.jobs = []
        result = overflow.apply()
        self.assertEqual(result["cancelled"], [{"key": "key1", "why": "job_not_waiting"}])
        overflow.apply()
        self.assertEqual(self.actions.cancelled, [1], "asked once")

    def test_a_running_run_is_left_alone(self):
        self.queue.jobs = [job(1)]
        overflow = self.overflow()
        overflow.apply()
        self.actions.add("key1", "in_progress")
        self.queue.jobs = []
        self.assertEqual(overflow.apply()["cancelled"], [])

    def test_a_run_that_started_after_the_listing_is_not_cancelled(self):
        self.queue.jobs = [job(1)]
        overflow = self.overflow()
        overflow.apply()
        self.queue.jobs = []
        self.actions.older = {1: {"id": 1, "display_title": "ci-burst key1", "status": "in_progress"}}
        self.assertEqual(overflow.apply()["cancelled"], [])

    def test_a_run_that_github_does_not_start_is_cancelled(self):
        self.queue.jobs = [job(1)]
        overflow = self.overflow()
        overflow.apply()
        self.now += 600
        self.assertEqual(overflow.apply()["cancelled"], [{"key": "key1", "why": "start_timeout"}])

    def test_a_run_past_the_listing_is_read_by_id_and_nothing_is_taken_as_lost(self):
        self.queue.jobs = [job(1), job(2)]
        overflow = self.overflow()
        overflow.apply()
        first = self.actions.listed.pop("key1")
        overflow.apply()  # records the id of key2
        self.actions.add("key1")
        overflow.apply()  # records the id of key1
        self.actions.listed.clear()
        self.actions.complete = False
        self.actions.older = {first["id"]: {**first, "status": "completed", "conclusion": "success"}}
        self.now += LOST_AFTER_SECONDS
        result = overflow.apply()
        states = {entry["key"]: entry.get("conclusion") for entry in result["reconciled"]}
        self.assertNotIn("lost", [entry["state"] for entry in result["reconciled"]])
        self.assertIn("deleted", states.values())

    def test_nothing_starts_without_the_run_list_the_queue_or_a_private_mirror(self):
        self.queue.jobs = [job(1)]
        overflow = self.overflow()
        self.actions.private_refusal = ObservationRefusal("GITHUB_REPOSITORY_NOT_PRIVATE")
        self.assertEqual(overflow.apply()["decision"], "refused")
        self.actions.private_refusal = None
        self.queue.refusal = ObservationRefusal("FORGEJO_UNAVAILABLE")
        self.assertEqual(overflow.apply()["decision"], "refused")
        self.queue.refusal = None
        overflow.apply()
        self.actions.fail_runs = ObservationRefusal("GITHUB_UNAVAILABLE")
        self.queue.jobs = [job(2)]
        self.assertEqual(overflow.apply()["decision"], "refused")
        self.assertEqual(len(self.actions.started), 1)

    def test_stop_cancels_every_open_run_only_with_apply(self):
        self.queue.jobs = [job(1), job(2)]
        overflow = self.overflow()
        overflow.apply()
        self.assertEqual(overflow.stop()["would_cancel"], ["key1", "key2"])
        self.assertEqual(self.actions.cancelled, [])
        self.assertEqual(overflow.stop(apply=True)["decision"], "stopped")
        self.assertEqual(self.actions.cancelled, [1, 2])

    def test_prune_deletes_only_offline_registrations_of_ended_runs(self):
        self.queue.jobs = [job(1), job(2)]
        overflow = self.overflow()
        overflow.apply()
        self.actions.add("key1", "completed", "cancelled")
        self.queue.jobs = []
        overflow.apply()
        self.queue.listed = (
            Registration(1, "u1", "ovf-key1", "offline", True),
            Registration(2, "u2", "ovf-key2", "offline", True),
            Registration(3, "u3", "lab-runner", "offline", False),
        )
        deleted = []

        class Client:
            def delete(self, runner_id):
                deleted.append(runner_id)
                return True

        self.assertEqual(overflow.prune(client=Client())["would_delete"], [1])
        self.assertEqual(overflow.prune(apply=True, client=Client())["deleted"], [1])
        self.assertEqual(deleted, [1])

    def test_one_unreadable_run_does_not_stop_the_pass_or_the_off_switch(self):
        self.queue.jobs = [job(1), job(2)]
        overflow = self.overflow()
        overflow.apply()
        overflow.apply()
        self.actions.add("key1", "completed", "success")

        def unreadable(run_id):
            raise ObservationRefusal("GITHUB_UNEXPECTED_SHAPE", "job times")

        self.actions.minutes = unreadable
        self.queue.jobs = [job(3)]
        result = overflow.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual([entry["key"] for entry in result["unsettled"]], ["key1"])
        self.actions.fail_runs = ObservationRefusal("GITHUB_UNAVAILABLE")
        stopped = overflow.stop(apply=True)
        self.assertEqual(stopped["decision"], "cleanup_failed")
        self.assertEqual(len(stopped["cancelled"]), 2)  # key3 has no run id yet

    def test_a_dispatch_outage_backs_off_and_its_reservations_are_released(self):
        self.queue.jobs = [job(number) for number in range(1, 40)]
        self.actions.fail_dispatch = ProviderRefusal("GITHUB_UNEXPECTED_STATUS", "HTTP 502", uncertain=True)
        overflow = self.overflow(max_running=40)
        for _ in range(120):
            overflow.apply()
            self.now += 60
        self.assertLess(self.keys, 12)
        self.now += 86_400
        overflow.apply()
        self.now += 86_400
        self.actions.fail_dispatch = None
        self.queue.jobs = []
        overflow.apply()  # lost
        overflow.apply()  # void
        self.assertEqual(overflow.ledger.used("2027-03"), 0)

    def test_unmatched_dispatches_are_released_when_the_full_listing_is_too_long(self):
        self.queue.jobs = [job(1)]
        self.actions.fail_dispatch = ProviderRefusal("GITHUB_UNAVAILABLE", "TimeoutError", uncertain=True)
        overflow = self.overflow()
        overflow.apply()
        self.actions.runs = lambda since, until=None: ([], until is not None)
        self.queue.jobs = []
        self.now += LOST_AFTER_SECONDS
        overflow.apply()
        self.assertEqual(overflow.status()["open_runs"], [])

    def test_a_pool_whose_inputs_are_refused_does_not_block_the_others(self):
        self.queue.jobs = [job(1), job(2, "large")]
        calls = []
        accept = self.actions.dispatch

        def dispatch(inputs):
            calls.append(inputs["runs_on"])
            if inputs["runs_on"] == "ubuntu-latest":
                raise ProviderRefusal("GITHUB_UNEXPECTED_STATUS", "HTTP 422")
            accept(inputs)

        self.actions.dispatch = dispatch
        self.overflow().apply()
        self.assertEqual(calls, ["ubuntu-latest", "big-16"])

    def test_runs_that_never_start_do_not_use_up_a_job_and_pause_the_pool(self):
        self.queue.jobs = [job(1)]
        overflow = self.overflow()
        overflow.apply()
        self.now += 600
        overflow.apply()
        self.actions.add("key1", "completed", "cancelled")
        self.actions.billed = 0
        self.assertEqual(overflow.apply()["held"], {"pool_paused_after_failures": 1})
        self.now += 600
        self.assertEqual(overflow.apply()["decision"], "launched")

    def test_runs_that_leave_their_job_waiting_pause_the_pool(self):
        self.queue.jobs = [job(number) for number in (1, 2, 3)]
        overflow = self.overflow()
        overflow.apply()
        for key in ("key1", "key2", "key3"):
            self.actions.add(key, "completed", "failure")
        self.assertEqual(overflow.apply()["held"], {"pool_paused_after_failures": 3})
        path = Path(self.directory) / "overflow.prom"
        overflow.write_metrics(path, {"decision": "idle", "held": {"x": 2}})
        self.assertIn('brake="pool:standard"} 1', path.read_text())
        self.assertIn('reason="x"} 2', path.read_text())

    def test_one_pass_creates_a_bounded_number_of_runs(self):
        self.queue.jobs = [job(number) for number in range(1, 30)]
        result = self.overflow(max_running=30).apply()
        self.assertEqual(len(result["dispatched"]), 8)
        self.assertEqual(result["held"], {"dispatch_rate_limit": 21})

    def test_an_idle_pass_calls_github_not_at_all(self):
        self.actions.private_refusal = ObservationRefusal("GITHUB_UNAVAILABLE")
        self.actions.fail_runs = ObservationRefusal("GITHUB_UNAVAILABLE")
        self.assertEqual(self.overflow().apply()["decision"], "idle")

    def sealed(self, registrar):
        text = CONFIG.format(max_running=4, wait=0, minutes=10_000).replace(
            'cleanup_token_env = "CLEANUP_TOKEN"',
            'cleanup_token_env = "CLEANUP_TOKEN"\nhandover_key_env = "HANDOVER_KEY"',
        )
        return Overflow(config(self.directory, text=text), observer=self.queue, github=self.actions,
                        registrar=registrar, clock=lambda: self.now, environ={"HANDOVER_KEY": "k" * 64})

    def test_with_a_handover_key_only_a_sealed_one_job_credential_leaves(self):
        names = []

        class Registrar:
            def register(self, name):
                names.append(name)
                return "0" * 36, "t" * 40

        self.queue.jobs = [job(1)]
        overflow = self.sealed(Registrar())
        overflow.apply()
        (inputs,) = self.actions.started
        self.assertNotIn("t" * 40, json.dumps(inputs))
        opened = subprocess.run(
            ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "100000", "-md", "sha256", "-a", "-A",
             "-pass", "env:K"],
            input=inputs["credential"].encode(), env={**os.environ, "K": "k" * 64}, capture_output=True, check=True,
        ).stdout.decode()
        self.assertEqual(opened, "0" * 36 + " " + "t" * 40)
        self.assertEqual(names, [f"ovf-{inputs['key']}"])

    def test_nothing_is_dispatched_when_the_forge_refuses_the_registration(self):
        class Registrar:
            def register(self, name):
                raise ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 403")

        self.queue.jobs = [job(1), job(2)]
        result = self.sealed(Registrar()).apply()
        self.assertEqual((result["decision"], self.actions.started), ("launch_failed", []))
        self.assertEqual(result["held"], {"paused_after_forge_refusal": 1})
        self.assertEqual(result["budget"]["used_and_reserved_minutes"], 0)

    def test_one_pass_at_a_time(self):
        overflow = self.overflow()
        with _single_writer(overflow.config.database):
            with self.assertRaises(StateRefusal):
                overflow.apply()

    def test_months_are_utc(self):
        self.assertEqual(month_of(datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc).timestamp()), "2026-12")


class ConfigTest(unittest.TestCase):
    def refused(self, old, new):
        with tempfile.TemporaryDirectory() as directory:
            text = CONFIG.format(max_running=4, wait=0, minutes=10_000).replace(old, new, 1)
            with self.assertRaises(ConfigRefusal) as caught:
                config(directory, text=text)
            return caught.exception.detail

    def test_unsafe_values_are_refused(self):
        self.assertIn("monthly_minutes", self.refused("monthly_minutes = 10000", "monthly_minutes = 5"))
        self.assertIn("labels", self.refused('labels = ["docker", "lint"]', 'labels = ["docker:host"]'))
        self.assertIn("job_timeout", self.refused("job_timeout_minutes = 110", "job_timeout_minutes = 360"))
        self.assertIn("cleanup", self.refused('"CLEANUP_TOKEN"', '"QUEUE_TOKEN"'))
        self.assertIn("unknown", self.refused("[limits]", "[limits]\nmax_runing = 1").lower())
        self.assertIn("env", self.refused('image = "host"', 'image = "host"\nenv = { "A B" = "x" }'))
        self.assertIn("image", self.refused('image = "host"', 'image = "a b"'))
        self.assertIn("token", self.refused("expose_registration_token = true\n", ""))

    def test_the_shipped_example_loads(self):
        example = Path(__file__).resolve().parents[1] / "deploy" / "overflow" / "overflow.example.toml"
        self.assertEqual([pool.name for pool in load_overflow(example).pools], ["standard", "large"])

    def test_a_job_without_labels_fits_no_pool(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(config(directory).pool_for(()))


class Transport:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def _answer(self, *request):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer).encode()

    def get(self, url, headers):
        return self._answer("GET", url)

    def post(self, url, headers, data, accepted=201):
        return self._answer("POST", url, data, accepted)


class GitHubActionsTest(unittest.TestCase):
    def actions(self, *answers):
        with tempfile.TemporaryDirectory() as directory:
            target = config(directory).github
        transport = Transport(*answers)
        return GitHubActions(target, transport, {"GITHUB_DISPATCH_TOKEN": "token"}), transport

    def test_only_a_client_error_proves_that_no_run_was_created(self):
        for detail, uncertain in (("HTTP 422", False), ("HTTP 502", True), ("TimeoutError", True)):
            client, _ = self.actions(ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", detail))
            with self.assertRaises(ProviderRefusal) as caught:
                client.dispatch({})
            self.assertEqual(caught.exception.uncertain, uncertain, detail)
            self.assertTrue(caught.exception.reason.startswith("GITHUB_"))

    def test_dispatch_names_the_workflow_and_ref(self):
        client, transport = self.actions({})
        client.dispatch({"key": "k"})
        _, url, data, accepted = transport.requests[0]
        self.assertTrue(url.endswith("/repos/example/app-mirror/actions/workflows/ci-burst-overflow.yml/dispatches"))
        self.assertEqual((json.loads(data), accepted), ({"ref": "main", "inputs": {"key": "k"}}, 204))

    def test_minutes_are_rounded_up_per_job_that_had_a_runner(self):
        times = {"started_at": "2027-01-01T00:00:00Z", "completed_at": "2027-01-01T00:02:01Z"}
        client, _ = self.actions({"jobs": [{"runner_id": 4, **times}, {"runner_id": 0, **times}]})
        self.assertEqual(client.minutes(1), 3)

    def test_a_public_mirror_is_refused(self):
        for answer in ({"private": False}, {"private": True, "visibility": "internal"}):
            client, _ = self.actions(answer)
            with self.assertRaises(ObservationRefusal):
                client.require_private_repository()


if __name__ == "__main__":
    unittest.main()

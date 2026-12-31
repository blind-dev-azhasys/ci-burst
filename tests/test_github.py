import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from support import Clock, FakeAws, quote, write_config

from ci_burst.config import load
from ci_burst.controller import Controller
from ci_burst.errors import ConfigRefusal, ObservationRefusal
from ci_burst.export import _config_snapshot
from ci_burst.github import API, MAX_RUNS, ConfiguredGitHubObserver, GitHubObserver, main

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
        path = Path(write_config(directory.name))
        text = path.read_text()
        start = text.index("[forgejo]")
        end = text.index("\n[", start + 1)
        path.write_text(text[:start] + '[github]\nrepository = "example/repo"\ntoken_env = "GH"\n' + text[end:])
        self.path = path
        self.config = load(path)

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
        self.assertEqual(caught.exception.reason, "GITHUB_APPLY_UNSUPPORTED")

    def test_both_forges_are_refused(self):
        self.path.write_text(self.path.read_text() + "\n[forgejo]\n")
        with self.assertRaises(ConfigRefusal):
            load(self.path)


if __name__ == "__main__":
    unittest.main()

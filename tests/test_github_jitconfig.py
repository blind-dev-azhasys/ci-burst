import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import write_config

from ci_burst.config import load
from ci_burst.errors import ObservationRefusal, Refusal
from ci_burst.forgejo import UrllibTransport
from ci_burst.github import API
from ci_burst.github_jitconfig import GitHubRunners, SsmJitConfigStore, provision_runner

INSTANCE = "i-0123456789abcdef0"
NAME = f"ci-burst-{INSTANCE}"
LABELS = ["self-hosted", "burst"]
TOKEN = "synthetic_token"
SECRET = base64.b64encode(b"synthetic-config").decode()


def answer(config=SECRET, runner_id=7, name=NAME, labels=LABELS):
    runner = {"id": runner_id, "name": name, "labels": [{"name": label} for label in labels]}
    return json.dumps({"runner": runner, "encoded_jit_config": config}).encode()


class FakeTransport:
    def __init__(self, body=None, post_error=None, delete_error=None):
        self.body = answer() if body is None else body
        self.post_error, self.delete_error = post_error, delete_error
        self.posts, self.deletes = [], []

    def post(self, url, headers, data):
        self.posts.append((url, json.loads(data)))
        if self.post_error:
            raise self.post_error
        return self.body

    def delete(self, url, headers):
        self.deletes.append(url)
        if self.delete_error:
            raise self.delete_error


class FakeSsm:
    def __init__(self, error=None, response=None):
        self.error = error
        self.response = {"Version": 1} if response is None else response
        self.puts = []

    def put_parameter(self, **request):
        self.puts.append(request)
        if self.error:
            raise self.error
        return self.response


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = load(str(write_config(Path(directory.name))))

    def provision(self, transport, ssm, instance=INSTANCE):
        runners = GitHubRunners("example/repo", TOKEN, transport)
        return provision_runner(instance, LABELS, runners, SsmJitConfigStore(self.config, "123456789012", ssm))

    def refusal(self, transport, ssm, **kwargs):
        with self.assertRaises(Refusal) as caught:
            self.provision(transport, ssm, **kwargs)
        text = f"{caught.exception.as_dict()}"
        self.assertNotIn(SECRET[:12], text)
        self.assertNotIn(TOKEN, text)
        return caught.exception

    def test_it_registers_and_stores_for_one_instance(self):
        transport, ssm = FakeTransport(), FakeSsm()
        self.assertEqual(self.provision(transport, ssm), 7)
        self.assertEqual(transport.posts, [(f"{API}/repos/example/repo/actions/runners/generate-jitconfig",
                                            {"name": NAME, "runner_group_id": 1, "labels": LABELS})])
        self.assertEqual(ssm.puts, [{"Name": f"/ci-burst/runner/jitconfig/{INSTANCE}", "Value": SECRET,
                                     "Type": "SecureString", "Tier": "Standard", "Overwrite": False,
                                     "Tags": [{"Key": "ci-burst:instance-arn", "Value":
                                               f"arn:aws:ec2:eu-central-1:123456789012:instance/{INSTANCE}"}]}])
        self.assertEqual(transport.deletes, [])

    def test_the_tier_follows_the_length(self):
        for length, tier in ((4096, "Standard"), (4097, "Advanced"), (8192, "Advanced")):
            ssm = FakeSsm()
            self.provision(FakeTransport(answer("A" * length)), ssm)
            self.assertEqual(ssm.puts[0]["Tier"], tier)

    def test_a_failed_store_removes_the_runner(self):
        for body, ssm in (
            (None, FakeSsm(error=RuntimeError(f"echo {SECRET}"))),
            (None, FakeSsm(response={})),
            (answer("A" * 8193), FakeSsm()),
        ):
            transport = FakeTransport(body)
            self.assertIn(self.refusal(transport, ssm).reason,
                          ("GITHUB_JITCONFIG_STORE_FAILED", "GITHUB_JITCONFIG_TOO_LARGE"))
            self.assertEqual(transport.deletes, [f"{API}/repos/example/repo/actions/runners/7"])

    def test_a_failed_removal_is_named(self):
        transport = FakeTransport(delete_error=ObservationRefusal("FORGEJO_UNAVAILABLE", "TimeoutError"))
        refusal = self.refusal(transport, FakeSsm(error=RuntimeError(SECRET)))
        self.assertEqual((refusal.reason, refusal.uncertain), ("GITHUB_RUNNER_NOT_REMOVED", True))
        self.assertIn("runner id 7", refusal.detail)

    def test_an_unexpected_answer_stores_nothing(self):
        for body, removed in (
            (b"not json " + SECRET.encode(), 0),
            (b"[]", 0),
            (answer(runner_id=True), 0),
            (answer(name="another"), 0),
            (answer(labels=["burst"]), 1),
            (answer(config=SECRET + "\n"), 1),
            (answer(config=None), 1),
        ):
            with self.subTest(body=body):
                transport, ssm = FakeTransport(body), FakeSsm()
                self.refusal(transport, ssm)
                self.assertEqual((len(transport.deletes), ssm.puts), (removed, []))

    def test_only_a_client_error_is_a_definite_rejection(self):
        for detail, uncertain in (("HTTP 409", False), ("HTTP 502", True)):
            error = ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", detail)
            refusal = self.refusal(FakeTransport(post_error=error), FakeSsm())
            self.assertEqual((refusal.reason, refusal.uncertain), ("GITHUB_UNEXPECTED_STATUS", uncertain))

    def test_a_bad_instance_id_registers_nothing(self):
        transport = FakeTransport()
        self.refusal(transport, FakeSsm(), instance="i-../x")
        self.assertEqual(transport.posts, [])

    def test_the_transport_posts_and_accepts_only_201(self):
        transport = UrllibTransport(1, 100)
        for status, accepted in ((201, True), (200, False)):
            response = io.BytesIO(b"{}")
            response.status = status
            with mock.patch.object(transport, "_open", return_value=response) as opened:
                if accepted:
                    self.assertEqual(transport.post(API, {}, b"x"), b"{}")
                else:
                    self.assertRaises(Refusal, transport.post, API, {}, b"x")
            request = opened.call_args.args[0]
            self.assertEqual((request.get_method(), request.data), ("POST", b"x"))


if __name__ == "__main__":
    unittest.main()

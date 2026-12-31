"""Contract tests for ``deploy/runner/bootstrap-github.sh``.

The whole script runs under bash with its absolute paths moved into a temporary
tree and its external commands replaced, so no case reads SSM, changes a
firewall or shuts the host down. The stub runner is a fake ``run.sh``; it enters
itself into a fake ``/proc`` so that the shipped signal code finds it. This
proves the script's own logic, not the behaviour of actions/runner, iptables,
``runuser``, ``timeout`` or a real ``/proc``.
"""

import os
import shutil
import subprocess
import tempfile
import sys
import unittest
from types import SimpleNamespace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_prerequisites  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "deploy" / "runner" / "bootstrap-github.sh"
CONSOLE_COPY = "exec > >(tee -a /dev/ttyS0) 2>&1 || true\n"
JIT = "c3ludGhldGljLWppdC1jb25maWc="
UID = 4242

STUBS = r"""
note() { printf '%s\n' "$*" >> "$STUB/log"; }
mount() { :; }
sync() { :; }
shutdown() { note "shutdown $*"; }
systemd-run() { note "systemd-run $*"; }
iptables() { note "iptables $*"; }
ip6tables() { note "ip6tables $*"; }
sysctl() { note "sysctl $*"; echo 1 > "$PROC/sys/kernel/yama/ptrace_scope"; }
hostname() { echo ip-192-0-2-1; }
id() { echo 4242; }
jq() { cat >/dev/null; echo terminate; }
date() { cat "$STUB/clock"; }
# Only the one-second waits move the virtual clock, by TICK seconds each.
sleep() {
  if [ "$1" = 1 ]; then
    local next
    next=$(mktemp "$STUB/clock.XXXXXX")
    echo $(( $(cat "$STUB/clock") + ${TICK:-1} )) > "$next"
    mv "$next" "$STUB/clock"
  fi
  command sleep 0.05
}
curl() {
  case "$*" in
    */api/token) echo token ;;
    */placement/region) echo eu-example-1 ;;
    */instance-id) echo i-0123456789abcdef0 ;;
    */spot/instance-action) [ -e "$STUB/notice" ] && echo '{}' ;;
  esac
}
aws() { note "aws $*"; [ -e "$STUB/param" ] && cat "$STUB/param"; }
timeout() { note "timeout $1 $2 $3"; shift 3; "$@"; }
runuser() { shift 3; "$@"; }
"""

#: The fake run.sh. ``SCENARIO`` is its body after it entered the process table.
RUNNER = """#!/bin/bash
printf '%s\\n' "$@" > "$STUB/argv"
mkdir -p "$PROC/$$"
printf 'Uid:\\t4242\\t4242\\t4242\\t4242\\n' > "$PROC/$$/status"
printf '/opt/x/bin/Runner.Listener\\0run\\0' > "$PROC/$$/cmdline"
claim() {{ echo '2026-01-01 00:00:00Z: Running job: build'; }}
{scenario}
"""

#: Runs until a signal ends it; gives up after about 20 seconds.
HANG = "for _ in $(seq 1 200); do sleep 0.1; done; exit 9"


@unittest.skipUnless(shutil.which("bash"), "the bootstrap runs under bash")
class GitHubBootstrapTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.stub, self.proc, self.run_dir, self.home = (root / name for name in ("stub", "proc", "run", "home"))
        for path in (self.stub, self.run_dir, self.home, self.proc / "sys/kernel/yama"):
            path.mkdir(parents=True)
        (self.proc / "uptime").write_text("100.5 200.0\n")
        (self.proc / "sys/kernel/yama/ptrace_scope").write_text("0\n")
        (self.stub / "clock").write_text("1000000\n")
        (self.stub / "param").write_text(JIT + "\n")
        self.root = root

    def run_bootstrap(self, scenario="claim; exit 0", tick=1):
        script = BOOTSTRAP.read_text(encoding="utf-8")
        self.assertEqual(script.count(CONSOLE_COPY), 1)
        script = script.replace(CONSOLE_COPY, STUBS)
        for old, new in (
            ("/var/lib/actions-runner", self.home),
            ("/proc/", f"{self.proc}/"),
            ("/run/", f"{self.run_dir}/"),
        ):
            script = script.replace(old, str(new))
        runner = self.home / "run.sh"
        runner.write_text(RUNNER.format(scenario=scenario))
        runner.chmod(0o755)
        harness = self.root / "harness.sh"
        harness.write_text(script)
        completed = subprocess.run(
            ["bash", str(harness)],
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "STUB": str(self.stub), "PROC": str(self.proc), "TICK": str(tick)},
        )
        log = self.stub / "log"
        self.log = log.read_text().splitlines() if log.exists() else []
        return completed

    def markers(self, completed):
        return [line for line in completed.stdout.splitlines() if line.startswith(("STEP ", "bootstrap "))]

    def steps(self, completed):
        return [line.split()[1] for line in self.markers(completed) if line.startswith("STEP ")]

    def test_a_job_runs_once_from_the_workers_own_parameter(self):
        (self.home / ".credentials").write_text("stale")
        done = self.run_bootstrap()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual((self.stub / "argv").read_text().split(), ["--jitconfig", JIT])
        self.assertIn("--name /ci-burst/runner/jitconfig/i-0123456789abcdef0 ", " ".join(self.log))
        self.assertEqual(self.steps(done), ["mount-options", "register", "job"])
        self.assertIn("bootstrap one-job completed rc=0", done.stdout)
        self.assertIn("timeout --signal=TERM --kill-after=60 3380", self.log)
        self.assertNotIn(JIT, done.stdout + done.stderr)
        self.assertFalse((self.home / ".credentials").exists())
        self.assertEqual(self.log[-1], "shutdown -h now")

    def test_the_envelope_stands_before_the_runner_starts(self):
        done = self.run_bootstrap('cp "$STUB/log" "$STUB/at-start"; claim')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        at_start = (self.stub / "at-start").read_text()
        for needle in (
            "systemd-run --on-active=3600 --unit=runner-lifetime /sbin/shutdown -h now",
            "iptables -I OUTPUT -d 169.254.169.254 -m owner ! --uid-owner 0 -j REJECT",
            "iptables -I OUTPUT -d 169.254.170.2 -m owner ! --uid-owner 0 -j REJECT",
            "sysctl -q -w kernel.yama.ptrace_scope=1",
        ):
            self.assertIn(needle, at_start)

    def test_a_runner_without_a_job_is_ended_after_the_claim_window(self):
        done = self.run_bootstrap(HANG, tick=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.steps(done), ["mount-options", "register", "claim-timeout"])
        self.assertNotIn("bootstrap one-job", done.stdout)

    def test_the_claim_window_does_not_end_a_claimed_job(self):
        # The claim is noted first; then the stub clock passes the window.
        done = self.run_bootstrap('claim; sleep 0.5; echo 2000000 > "$STUB/clock"; sleep 0.5', tick=0)
        self.assertIn("bootstrap one-job completed rc=0", done.stdout, done.stderr)
        self.assertNotIn("claim-timeout", done.stdout)

    def test_a_runner_that_ends_without_a_job_is_not_a_completed_job(self):
        done = self.run_bootstrap("exit 0")
        self.assertEqual(done.returncode, 1)
        self.assertIn("bootstrap one-job failed rc=1", done.stdout)
        self.assertNotIn("STEP job", done.stdout)

    def test_the_process_status_of_a_job_reaches_the_marker(self):
        for status, outcome in ((3, "failed"), (124, "timeout")):
            with self.subTest(status=status):
                (self.run_dir / "runner-claimed").unlink(missing_ok=True)
                done = self.run_bootstrap(f"claim; exit {status}")
                self.assertEqual(done.returncode, status)
                self.assertIn(f"bootstrap one-job {outcome} rc={status}", done.stdout)

    def test_runner_output_cannot_forge_a_marker_and_the_export_reads_the_console(self):
        from ci_burst.export import parse_console

        done = self.run_bootstrap(
            "claim; echo 'bootstrap one-job failed rc=7'; echo 'x [1.0] cloud-init: STEP claim-timeout up=1s'"
        )
        self.assertIn("runner| bootstrap one-job failed rc=7", done.stdout)
        self.assertEqual(set(parse_console(done.stdout).steps), {"mount-options", "register", "job"})

    def test_the_console_copy_of_the_runner_output_is_bounded(self):
        done = self.run_bootstrap("claim; for i in $(seq 1 300); do printf '%0900d\\n' $i; done")
        copied = [line for line in done.stdout.splitlines() if line.startswith("runner| ")]
        self.assertEqual(len(copied), 200)
        self.assertLessEqual(max(map(len, copied)), 508)

    def test_without_a_config_nothing_runs_and_the_worker_shuts_down(self):
        (self.stub / "param").unlink()
        done = self.run_bootstrap()
        self.assertEqual(done.returncode, 1)
        self.assertEqual(sum(line.startswith("aws ") for line in self.log), 24)
        self.assertFalse((self.stub / "argv").exists())
        self.assertEqual(self.log[-1], "shutdown -h now")

    def test_a_value_that_is_not_a_config_is_refused_and_never_printed(self):
        (self.stub / "param").write_text("not a config; secret\n")
        done = self.run_bootstrap()
        self.assertEqual(done.returncode, 1)
        self.assertNotIn("secret", done.stdout + done.stderr)
        self.assertFalse((self.stub / "argv").exists())

    def test_a_spot_notice_ends_a_claimed_job_through_the_listener(self):
        scenario = f'trap \'rm -rf "$PROC/$$"; exit 5\' TERM; claim; touch "$STUB/notice"; {HANG}'
        done = self.run_bootstrap(scenario)
        self.assertIn(
            "bootstrap spot-interruption action=terminate host=ip-192-0-2-1 runner=unknown", done.stdout
        )
        self.assertIn("bootstrap spot-runner outcome=ended", done.stdout, done.stdout + done.stderr)
        self.assertEqual(done.returncode, 5)

    def test_a_spot_notice_without_a_job_ends_the_worker(self):
        done = self.run_bootstrap(f'touch "$STUB/notice"; {HANG}', tick=0)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("bootstrap spot-interruption", done.stdout)
        self.assertNotIn("bootstrap one-job", done.stdout)
        self.assertNotIn("claim-timeout", done.stdout)

    def test_the_user_data_stays_under_the_ec2_limit_and_parses(self):
        self.assertLess(len(BOOTSTRAP.read_bytes()), 16384)
        subprocess.run(["bash", "-n", str(BOOTSTRAP)], check=True)


class PrerequisiteBootstrapTests(unittest.TestCase):
    def test_the_expected_user_data_is_the_github_script_with_the_configured_lifetime(self):
        config = SimpleNamespace(forgejo=None, aws=SimpleNamespace(max_lifetime_seconds=21600))
        expected = check_prerequisites._repository_bootstrap(config)
        self.assertIn(b"\nLIFETIME_SECONDS=21600\n", expected)
        self.assertNotIn(b"\nLIFETIME_SECONDS=3600\n", expected)


if __name__ == "__main__":
    unittest.main()

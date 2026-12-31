## Why

ci-burst reads only a Forgejo queue. A repository on GitHub with self-hosted runners cannot use it.

## What Changes

- Add an experimental read-only reader of the queued jobs of one GitHub repository, run by hand.
- A `[github]` table may replace `[forgejo]`: `plan` then reads GitHub, and `apply` refuses.
- Add `deploy/runner/bootstrap-github.sh`: one `actions/runner` job from a just-in-time config that it
  reads from `/ci-burst/runner/jitconfig/<instance-id>`. Nothing launches it yet.
- Add a module that registers one just-in-time runner and stores that config. Nothing calls it yet.
- The Forgejo worker and every AWS permission stay as they are.

## Capabilities

### New Capabilities

- `github-queue-observation`: count the queued GitHub Actions jobs that a worker label set can run.

### Modified Capabilities

None.

## Impact

`ci_burst/github.py`, `ci_burst/github_jitconfig.py`, a POST in the shared transport, the configuration loader, the choice of observer, the new script and their tests. No dependency, no schema change, no cloud call.

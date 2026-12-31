## Why

ci-burst reads only a Forgejo queue. A repository on GitHub with self-hosted runners cannot use it.

## What Changes

- Add an experimental read-only reader of the queued jobs of one GitHub repository, run by hand.
- A `[github]` table may replace `[forgejo]`: `plan` then reads GitHub. `apply` refuses unless
  `github.qualification` is `live-verified`.
- Add `deploy/runner/bootstrap-github.sh`: one `actions/runner` job from a just-in-time config that it
  reads from `/ci-burst/runner/jitconfig/<instance-id>`.
- `apply` registers one just-in-time runner for an instance that it launched and stores that config, with
  a runner token that is not the queue token.
- `prune-registrations` also deletes stale GitHub runners.
- Add example IAM policies for GitHub and `docs/github.md`. The Forgejo worker and its permissions stay
  as they are.
- Nothing here has run against GitHub or AWS. The worker image is a manual step.

## Capabilities

### New Capabilities

- `github-queue-observation`: count the queued GitHub Actions jobs that a worker label set can run.

### Modified Capabilities

None.

## Impact

`ci_burst/github.py`, `ci_burst/github_jitconfig.py`, a POST in the shared transport, the configuration loader, the choice of observer, the new script and their tests. No dependency and no schema change. A qualified `[github]` `apply` calls EC2, SSM and GitHub.

## Why

A Forgejo instance with busy runners queues jobs. A project that mirrors to GitHub already has GitHub-hosted
capacity, included in its plan, that stands idle.

## What Changes

- Add `ci-burst overflow`: dispatch a workflow in the GitHub mirror for a waiting Forgejo job; that run registers
  an ephemeral Forgejo runner and takes the job by its handle.
- Bound it by running limits, a monthly minute budget and a queue-wait delay.
- Add the worker workflow, its script, a self-test workflow, an example configuration and `docs/overflow.md`.

## Capabilities

### New Capabilities

- `github-hosted-overflow`: run waiting jobs of one Forgejo repository on GitHub-hosted runners.

### Modified Capabilities

None.

## Impact

New modules `ci_burst/overflow*.py`, a job name on the observed attempt, a status argument on the transport's POST
and a new CLI command. No new dependency. The AWS path is unchanged.

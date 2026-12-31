## Why

ci-burst reads only a Forgejo queue. A repository on GitHub with self-hosted runners cannot use it.

## What Changes

- Add an experimental read-only reader of the queued jobs of one GitHub repository, run by hand.
- The controller, the configuration, the worker and every AWS permission stay as they are.

## Capabilities

### New Capabilities

- `github-queue-observation`: count the queued GitHub Actions jobs that a worker label set can run.

### Modified Capabilities

None.

## Impact

`ci_burst/github.py` and its tests. No dependency, no schema change, no cloud call.

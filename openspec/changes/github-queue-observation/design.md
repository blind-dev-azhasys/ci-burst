## Context

GitHub has no one request for the queued jobs of a repository. The reader lists the queued and the
in-progress runs, then the jobs of each run.

## Goals / Non-Goals

Goal: learn the demand that a worker would cover, without a launch. Non-goal: launch, registration,
cleanup (`apply` refuses a `[github]` file), or a general forge interface (issue #407 owns that seam).

## Decisions

- One page of 100 for each list, and at most 50 unfinished runs. Above that the read refuses, because a
  partial count is not a safe count. One read costs at most 52 requests.
- A job is demand when its status is `queued` and the worker has each of its labels, ignoring case.

## Open decision: the worker credential

A GitHub registration token expires after one hour, so one stored value does not work.

| Option | For | Against |
|---|---|---|
| The controller side creates a just-in-time runner config for each worker and stores it for that worker only | One runner, one job; no reusable secret on the worker | New write permission for a launch identity; new bootstrap |
| A separate timer refreshes a registration token in the stored parameter | Closest to today | A job that reads it can register more runners for up to one hour |
| The worker holds a token that can create runners | Simple | Job code could reach an administrator credential: rejected |

Proposed: the first option. It needs the maintainer's decision before any launch code.

## Risks / Trade-offs

Rate limits: one pass a minute at the upper bound is about 3100 requests an hour.

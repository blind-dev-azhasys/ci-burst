## Context

GitHub has no one request for the queued jobs of a repository. The reader lists the queued and the
in-progress runs, then the jobs of each run.

## Goals / Non-Goals

Goal: learn the demand that a worker would cover, then cover it once an operator has qualified it. Non-goal:
a general forge interface (issue #407 owns that seam).

## Decisions

- One page of 100 for each list, and at most 50 unfinished runs. Above that the read refuses, because a
  partial count is not a safe count. One read costs at most 52 requests.
- A job is demand when its status is `queued` and the worker has each of its labels, ignoring case.

## The worker credential

A GitHub registration token expires after one hour, so one stored value does not work.

| Option | For | Against |
|---|---|---|
| The controller side creates a just-in-time runner config for each worker and stores it for that worker only | One runner, one job; no reusable secret on the worker | New write permission for a launch identity; new bootstrap |
| A separate timer refreshes a registration token in the stored parameter | Closest to today | A job that reads it can register more runners for up to one hour |
| The worker holds a token that can create runners | Simple | Job code could reach an administrator credential: rejected |

Built: the first option.

## Launch

- The controller calls the runner step only for the instance that its own request returned, after the
  ledger holds the instance id. No later pass sends that intent, so no schema change is needed for "once".
- An instance from a failed or interrupted step, or one that only the inventory shows, gets no config and
  ends itself. It is never terminated early and never given a second runner.
- Before a launch or a resend, the controller reads the runner token, lists runners and builds the SSM
  client. A failure sends nothing. It does not prove that `ssm:PutParameter` is allowed: a missing grant
  costs one instance on each pass until the futile launch hold or the budget stops it.
- The worker policy compares the parameter's `ci-burst:instance-arn` tag with `ec2:SourceInstanceARN`.
- The script prints the `register` step when it has read the config, not when GitHub accepts the runner,
  so the futile launch hold does not see a runner that GitHub rejects.

## Worker script

`bootstrap-github.sh` assumes the first option. It is a separate file, because another deployment pins
`bootstrap.sh`. It keeps the metadata block, the ptrace limit, the lifetime timer, the claim window,
the Spot notice and the console markers.

- The claim is the `Running job:` line of the runner output. No job code runs before it.
- `run.sh --jitconfig` puts the config in the process arguments and in files of the runner account.
  Job code can read both. The config is good for one runner.
- The `one-job` marker reports the runner process. It never reports the job result.

Not built: a worker image with `actions/runner` in `/var/lib/actions-runner`, owned by the `runner`
account (manual, `docs/github.md`), and deletion of used parameters.

## Stale runners

`prune-registrations` uses the Forgejo clocks: a `ci-burst-i-...` runner that is offline and not busy
one lifetime plus the margin after first sight is deleted after a second read. The name stands in for
the Forgejo uuid. SSM parameters are not deleted.

## Storing the config

`ci_burst/github_jitconfig.py` registers the runner `ci-burst-<instance-id>` in runner group 1 with the
worker labels and writes the config once. It never replaces a parameter.

- A standard parameter holds 4096 characters. A longer config is an advanced parameter, up to 8192
  characters, which AWS charges for. A longer one refuses.
- A failed store removes the registration. A failed removal refuses with the runner id.
- A POST that gives no runner id can leave a registration. The refusal says `uncertain`.

## Only a live test can prove

- the runner endpoints, their answers and the token permissions; group 1 and the labels;
- the length of a real config, `PutParameter` with tags, and the worker's tag condition on both its own
  and another parameter;
- that one queued job runs once, and that GitHub removes or the prune finds what is left;
- that a config is read inside the script's 24 reads.

Not verified: the script with a real runner, a real instance or a real `/proc`. The claim line, the
exit statuses and the effect of TERM on the listener come from no pinned runner version.

## Risks / Trade-offs

Rate limits: one pass a minute at the upper bound is about 3100 requests an hour.

# Overflow to GitHub-hosted runners

When your own Forgejo runners are busy, `ci-burst overflow apply` runs a waiting job on a GitHub-hosted runner in
the GitHub mirror of the same project. Forgejo stays the only scheduler and result authority, and your workflows
do not change. No AWS account is involved.

```text
Forgejo queue --> ci-burst overflow apply --> workflow_dispatch on the mirror
      ^                                              |
      +---- one job by its handle <---- ephemeral forgejo-runner on a GitHub-hosted VM
```

Status: experimental. The worker passes its self-test on GitHub-hosted x64, arm64 and 4-core larger runners
against Forgejo 17.0.3. Two dependency-install and typecheck jobs of a real project passed through the worker in a
local rehearsal. One typecheck job of a real project then ran on a GitHub-hosted runner, dispatched by the
controller, reached its private forge through a relay and was recorded as a success. A permanent deployment has not
run yet. It needs a Forgejo with job handles (15 or later).

## Before you adopt it

- **GitHub's terms.** GitHub-hosted runners are for the software project of the repository they run in. Point a
  deployment only at the mirror of the same project, and read the current
  [additional product terms](https://docs.github.com/en/site-policy/github-terms/github-terms-for-additional-products-and-features).
  Using them as capacity for another forge is not named there either way; that decision is yours.
- **Your code and job secrets go to GitHub.** An overflowed job receives its Forgejo secrets on a GitHub VM.
  Overflow only jobs for which that is acceptable.
- **The job must not need your network.** A GitHub VM cannot reach your registry, cache or vault.
- **Cost.** Minutes are free only inside the plan's included usage. Larger runners cost a multiple of the
  standard one. `limits.monthly_minutes` bounds this deployment, not the account: also set a GitHub budget that
  stops usage.

## Choose what may overflow

A job overflows only when one `[[pool]]` offers **all** its `runs-on` labels and admits its name (`jobs`,
shell-style patterns). Labels that your runners share between jobs that need your network and jobs that do not are
the common case: list the portable jobs in `jobs`, or give them a label of their own. Job names are matched
across workflows, so keep them distinct.

A job that reads the address of an in-network cache from its environment can be pointed elsewhere with the pool's
`env` table. The values are visible in the dispatch: never put a secret there.

## Set up

1. **In the mirrored project**, through a pull request on Forgejo, add
   `deploy/overflow/ci-burst-overflow.yml` as `.github/workflows/ci-burst-overflow.yml` and
   `deploy/overflow/worker.sh` as `.github/ci-burst/worker.sh`. A commit made on GitHub is overwritten by the
   mirror. Where your GitHub organization restricts actions, allow `actions/checkout`.
2. **On the mirror**, set:
   - variable `CI_BURST_FORGE_URL`: the forge's base URL;
   - variable `CI_BURST_FORGE_CONNECT` (optional): `ip:port` of a TCP relay, for a forge that public DNS does not
     name. The URL and the TLS check stay the same; job containers follow the same route;
   - secret `CI_BURST_REGISTRATION_TOKEN`: a **repository-scoped** runner registration token. Never an instance or
     organization token.
### Keep the registration token off GitHub (recommended)

With `forgejo.handover_key_env` or `handover_key_file`, the controller registers each ephemeral runner itself and
dispatches only that runner's credential, encrypted with the key. The mirror then needs the secret
`CI_BURST_HANDOVER_KEY` (the same value, at least 32 random bytes, for example `openssl rand -hex 32`) and **no**
`CI_BURST_REGISTRATION_TOKEN`. A stolen key opens one-job credentials; it cannot register runners. In exchange,
`apply` holds the write token (`cleanup_token_env`), which needs repository administration. The controller needs
`openssl`.

3. **Prove the worker first**: add `ci-burst-overflow-selftest.yml` to a disposable repository and dispatch it. It
   starts a throwaway Forgejo on the runner and needs no secret.
4. **On the controller**, copy `deploy/overflow/overflow.example.toml`, then run:

```sh
ci-burst overflow plan  --config overflow.toml    # read-only for Forgejo and GitHub
ci-burst overflow apply --config overflow.toml    # every minute, from a timer or CronJob
ci-burst overflow prune --config overflow.toml --apply   # hourly
```

`deploy/overflow/ci-burst-overflow*.service` and `.timer` run these in the controller image with podman.

Use one configuration, state database and registration secret for each repository. Run one `apply` at a time for a
database; a second one refuses with `STATE_LOCKED`. Keep the database on persistent storage: it is the only record
of the minutes already used.

## What one pass does

1. Reconciles earlier runs. A finished run is charged its billed minutes. A run that cannot be read is reported
   under `unsettled` and keeps its slot; it does not stop the others.
2. Reads the queue. An unreadable queue or run list starts nothing.
3. Cancels a run that GitHub has not started when its job no longer waits, or after
   `limits.start_timeout_seconds` (default 600).
4. Checks that the mirror is private (not public or internal), then dispatches, oldest job first, within
   `max_running`, each pool's `max_running`, `max_dispatches_per_pass` (default 8, for GitHub's limit on creating
   runs) and the month's budget. A dispatch reserves the whole run limit until the run ends.

A job gets at most `limits.max_dispatches_per_job` workers (default 2); a run that never got a machine does not
count, up to three times that number of dispatches. If another runner takes the job first, the worker ends without
running anything.

## When something fails

| Situation | What happens |
| --- | --- |
| Dispatch outcome unknown | Not repeated until ten minutes show that no run exists (`lost`). After a day the reservation is released |
| GitHub refuses or cannot be reached | All dispatches pause, from one minute, doubling to 30 |
| GitHub rejects a pool's inputs (422) | Only that pool pauses |
| GitHub starts no runner in time | The run is cancelled and the pool pauses for `start_timeout_seconds` |
| Three runs of a pool in a row end with their job still waiting | The pool pauses and then probes with one run |

## Watch and stop

```sh
ci-burst overflow apply  --config overflow.toml --metrics-file /var/lib/node_exporter/overflow.prom
ci-burst overflow status --config overflow.toml
ci-burst overflow stop   --config overflow.toml          # dry run
ci-burst overflow stop   --config overflow.toml --apply  # cancel every open run
```

Alert on `ci_burst_overflow_pass_refused`, `ci_burst_overflow_paused`, `ci_burst_overflow_lost_runs`, a budget close
to used, and a `ci_burst_overflow_written_timestamp_seconds` that stops moving.

Stop the timer before `stop --apply`. A run dispatched seconds ago has no known id yet; run `stop` again.
Disabling the workflow on the mirror also stops all new workers.

## Security

- A job container gets no Docker socket and no privilege. A job that asks for `--privileged`, the host's process
  namespace or host mounts through `container` or `services` does not get them; the self-test checks this.
- A `host` pool gives job steps the whole disposable VM, where they have root. Assume such a job can read the
  **registration token** from the machine and register its own runner for that repository. A pool with
  `image = "host"` therefore needs `expose_registration_token = true`; use it only where every author of a job is
  already trusted with the repository's secrets.
- The registration token is a secret of the mirror: anyone who can change a workflow there can read it, and can
  register a runner for **that one repository**. Protect the mirrored branch and reset the token if in doubt.
- The forge URL comes from a repository variable, not from the dispatch, so a dispatch cannot send the token
  elsewhere.
- The controller's GitHub token needs only Actions read and write on the mirror. The queue token and the prune
  token must differ.
- The two notes on the registration token above apply only without a handover key. With one, a `host` job can
  read the key, and with it could open the credential of another waiting run: keep `host` pools for trusted authors.

## Limits

- One deployment serves one repository, and each counts only its own minutes and runs. GitHub's concurrency, API
  quota and spending are shared by the account: divide the budget between deployments and set a GitHub spending
  limit. A run that someone re-runs by hand on GitHub is not counted.
- Linux only, x64 or arm64. A GitHub-hosted job ends after six hours; a pool allows at most 350 minutes.
- A standard private runner has 2 vCPU and 8 GB; heavier jobs need a larger-runner pool.
- A job's `services` and artifact steps depend on what the GitHub VM can reach, as for any remote runner.
- The forge's job cache is off on these workers.

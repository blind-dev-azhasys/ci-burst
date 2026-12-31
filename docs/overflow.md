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
local rehearsal. No job of a real project has run on GitHub, and no relay to a private forge has been used from
GitHub. It needs a Forgejo with job handles (15 or later).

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
3. **Prove the worker first**: add `ci-burst-overflow-selftest.yml` to a disposable repository and dispatch it. It
   starts a throwaway Forgejo on the runner and needs no secret.
4. **On the controller**, copy `deploy/overflow/overflow.example.toml`, then run:

```sh
ci-burst overflow plan  --config overflow.toml    # read-only for Forgejo and GitHub
ci-burst overflow apply --config overflow.toml    # every minute, from a timer or CronJob
ci-burst overflow prune --config overflow.toml --apply   # hourly
```

Use one configuration, state database and registration secret for each repository. Run one `apply` at a time for a
database; a second one refuses with `STATE_LOCKED`. Keep the database on persistent storage: it is the only record
of the minutes already used.

## What one pass does

1. Checks that the mirror is private, and reconciles earlier runs. A finished run is charged its billed minutes.
2. Reads the queue. An unreadable queue or run list starts nothing.
3. Cancels a run that GitHub has not started when its job no longer waits, or after
   `limits.start_timeout_seconds` (default 600).
4. Dispatches, oldest job first, within `max_running`, each pool's `max_running` and the month's budget. A
   dispatch reserves the whole run limit until the run ends.

A job gets at most `limits.max_dispatches_per_job` workers (default 2). A dispatch whose outcome is unknown is not
repeated until ten minutes show that no run exists, and keeps its reservation. If another runner takes the job
first, the worker ends without running anything.

## Watch and stop

```sh
ci-burst overflow status --config overflow.toml --metrics-file /var/lib/node_exporter/overflow.prom
ci-burst overflow stop   --config overflow.toml          # dry run
ci-burst overflow stop   --config overflow.toml --apply  # cancel every open run
```

Stop the timer before `stop --apply`. Disabling the workflow on the mirror also stops all new workers.

## Security

- A job container gets no Docker socket and no privilege. A `host` pool gives job steps the whole disposable VM,
  including the runner's one-job credential.
- The registration token is a secret of the mirror: anyone who can change a workflow there can read it, and can
  register a runner for **that one repository**. Protect the mirrored branch and reset the token if in doubt.
- The forge URL comes from a repository variable, not from the dispatch, so a dispatch cannot send the token
  elsewhere.
- The controller's GitHub token needs only Actions read and write on the mirror. The queue token and the prune
  token must differ.

## Limits

- Linux only, x64 or arm64. A GitHub-hosted job ends after six hours; a pool allows at most 350 minutes.
- A standard private runner has 2 vCPU and 8 GB; heavier jobs need a larger-runner pool.
- A job's `services` and artifact steps depend on what the GitHub VM can reach, as for any remote runner.
- The forge's job cache is off on these workers.

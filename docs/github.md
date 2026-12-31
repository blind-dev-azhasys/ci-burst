# GitHub workers (experimental)

`apply` can launch one `actions/runner` job for each queued GitHub job. No part of this path has run
against a real repository or AWS account: treat it as untested until your own live test passes.

## Configuration

A `[github]` table replaces `[forgejo]`:

```toml
[github]
repository = "example/repo"
token_file = "github-queue.token"           # read-only: Actions read
runner_token_file = "github-runner.token"   # fine-grained: Administration read and write
qualification = "fixtures-only"             # "live-verified" only after the live test below
```

`token_env` and `runner_token_env` name environment variables instead of files. The two tokens must
differ. The shipped systemd units mount `forgejo.token`; mount your token files in its place.
`apply` refuses while `qualification` is `fixtures-only`; `plan` does not need it.

## Jobs of different sizes

A deployment counts only the jobs whose labels its workers all have, so run one deployment for each
machine size. Give each its own `deployment` name, label, `state.database` and `aws.instance_types`,
and have the job name the label in `runs-on`:

| `deployment` | `worker.labels` | `aws.instance_types` | `runs-on` |
|---|---|---|---|
| `ci-small` | `["burst-small"]` | `["m7g.large"]` | `burst-small` |
| `ci-medium` | `["burst-medium"]` | `["m7g.2xlarge"]` | `burst-medium` |
| `ci-large` | `["burst-large"]` | `["m7g.8xlarge"]` | `burst-large` |

The types are arm64, as the image is. Each deployment has its own `budget` and
`controller.max_instances` (more than 1 runs that many workers at once), so the spend bound is their sum,
and all of them share the account's Spot vCPU quota. A job with no matching label starts no worker.

## Jobs longer than one hour

A `[github]` deployment may set `aws.max_lifetime_seconds` from 3600 up to 21600. Set
`LIFETIME_SECONDS` in `bootstrap-github.sh` to the same value before you publish the launch template; a
job ends 120 seconds before it. `apply` cannot read that value back: a smaller one ends jobs early, and a
larger one is cut off by the reaper at the configured age. Each launch reserves the whole lifetime at the
price ceiling, so raise `budget.allowance` with it. A Spot interruption loses more work on a long job.

## AWS

Copy these examples from `deploy/iam/` and replace the account, Region and ids:

| File | Attach to |
|---|---|
| `scaling-policy.json` | the controller, as for Forgejo |
| `github-controller-policy.json` | the controller, in addition |
| `github-worker-policy.json` | the worker role that the launch template names |
| `github-parameter-cleanup-policy.json` | the identity that runs `prune-registrations` |

A worker reads a parameter only when its `ci-burst:instance-arn` tag is its own ARN. The worker role
must have no other `ssm:GetParameter` grant; `AmazonSSMManagedInstanceCore` gives one for every
parameter. The default `aws/ssm` key needs no KMS grant.

## Worker image and launch template

`deploy/runner/image/provision.sh` installs a pinned, checksum-verified `actions/runner` in
`/var/lib/actions-runner`, owned by the unprivileged `runner` account, so `build base`
([image README](../deploy/runner/image/README.md)) makes an image that serves both forges. That build
has not run since the runner was added. Publishing a launch template version with the image, the worker
role and `deploy/runner/bootstrap-github.sh` as user data is a manual step.

## What `apply` does

Before a launch it lists the repository's runners with the runner token and builds the SSM client. A
failure launches nothing (`github_runner_unready`). After AWS returns an instance it registers
`ci-burst-<instance-id>` and stores the config once. If that fails (`github_runner_not_provisioned`),
or the run is interrupted, or the ledger learns of the instance only from the inventory, the instance
gets no config, is never given a second one and ends by itself. The next pass may launch another
worker; the budget, the claim grace and the futile launch hold bound that.

## Cleanup

`[registration_cleanup]` with `ci-burst prune-registrations` deletes `ci-burst-i-...` runners that are
offline and not busy one hour plus the margin after it first saw them. Its token needs Administration
read and write and must differ from the queue token.

The same run also deletes runner configs under `/ci-burst/runner/jitconfig/` that were written longer ago
than one worker lifetime plus the margin, up to the same cap, whatever became of their runner. It reports
them under `parameters`, and a dry run only lists them. It needs `ssm:GetParametersByPath` and
`ssm:DeleteParameter` (`github-parameter-cleanup-policy.json`); without them the run reports
`prune_failed` and still prunes the runners.

## Live test before `live-verified`

On a disposable repository, set `qualification = "live-verified"` for the test only and check that:

1. the runner token creates, lists and deletes runners, and runner group 1 and your labels match jobs;
2. the config fits in a parameter, and the worker reads its own and is refused another one;
3. one queued job runs once, the worker terminates, and no runner stays registered;
4. a worker without a config ends by itself;
5. the prune dry run names only stale runners and configs.

If any check fails, set the value back to `fixtures-only`.

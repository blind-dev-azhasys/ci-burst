## Context

Forgejo 15 added job handles and `one-job --handle`. GitHub-hosted runners are disposable VMs with Docker.

## Decisions

- **The GitHub VM is a Forgejo runner**, not a translation of the workflow to GitHub Actions. Workflows stay
  unchanged and results need no copying. Rejected: generating GitHub workflows from Forgejo ones, which would be a
  second scheduler and a second result authority.
- **A repository registration token is a secret of the mirror.** Rejected: registering on the controller and
  passing the runner credential as a dispatch input, which readers of the repository could see.
- **The run name carries the ledger key**, because a dispatch returns no run id.
- **A separate configuration file and ledger**, so nothing here needs AWS or touches its state.

## Risks

- The included minutes are shared by the whole account; the budget here counts only its own runs.
- GitHub's terms tie hosted runners to the repository's own software project.

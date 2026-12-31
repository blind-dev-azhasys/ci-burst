## 1. Read-only queue

- [x] 1.1 Reader, command and synthetic tests

## 2. Later, after the credential decision

- [x] 2.1 Configuration and `plan`; `apply` refuses
- [x] 2.2a Worker bootstrap script and tests with stubs
- [x] 2.2b Module that registers one just-in-time runner and stores its config, tests with fakes
- [x] 2.2b2 Controller calls it after a launch, with its own write token; tests with fakes
- [x] 2.2c Example IAM policies for the parameter (not applied to any account)
- [x] 2.2d Worker image recipe installs `actions/runner`; no image built from it yet
- [x] 2.3 Stale runner cleanup in `prune-registrations`; tests with fakes
- [x] 2.3b Deletion of used SSM parameters, by age, in `prune-registrations`; tests with fakes
- [ ] 2.4 One qualified canary job

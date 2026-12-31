## 1. Read-only queue

- [x] 1.1 Reader, command and synthetic tests

## 2. Later, after the credential decision

- [x] 2.1 Configuration and `plan`; `apply` refuses
- [x] 2.2a Worker bootstrap script and tests with stubs
- [x] 2.2b Module that registers one just-in-time runner and stores its config, tests with fakes
- [ ] 2.2b2 Controller calls it after a launch, with its own write token from the configuration
- [ ] 2.2c IAM for the parameter
- [ ] 2.2d Worker image with `actions/runner`
- [ ] 2.3 Registration cleanup
- [ ] 2.4 One qualified canary job

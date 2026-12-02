## v0.3.1 (2026-12-02)

### Fix

- redact sensitive host information from ntfy notifications #3
- remove the host names from the ntfy notifications

## v0.3.0 (2026-12-02)

### Feat

- run rsync as a tmux job on production (copy method A) #2
- run rsync as a tmux job on production (copy method A)
- add --resume RUN_ID with a local journal of the complete steps
- try again after network errors in post-start and ntfy
- copy with rsync --partial and repeat the copy after a connection error
- run the changing steps as tmux jobs on the test hosts
- add the tmux job runner for the test hosts
- try again after SSH connection errors
- add the existing source files and tests

### Fix

- do not try ssh again after an authentication failure
- remove the new lock again if another test host has a foreign lock

### Refactor

- convert the script into the replicate_confluence package

## v0.2.0 (2026-12-01)

### Feat

- **pyproject**: add a version parameter
- initial commit

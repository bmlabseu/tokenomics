## What this changes

<!-- One paragraph. What behaviour is different after this merges? -->

## Why

<!-- Link the issue or discussion. If there isn't one and the change is bigger
     than ~50 lines, read CONTRIBUTING.md before going further. -->

Closes #

## How it was verified

<!-- What you ran, and what you looked at to believe it worked. -->

- [ ] `make check` is green locally
- [ ] New behaviour has a test that fails without the change
- [ ] Migrations included if models changed (`makemigrations --check` passes)
- [ ] `make schema` re-run and `schema.yaml` committed, if API shapes changed

## Invariants

`CLAUDE.md` documents the failure modes where the obvious alternative is wrong
and produces no error. Tick what applies, and say a word about anything you were
unsure of.

- [ ] Tenant identity still comes from the credential, never the payload
- [ ] Every new analytical query goes through `TenantQuery`
- [ ] Foreign-tenant access returns 404, never 403
- [ ] Money stays integer micros
- [ ] Metrics ship in an envelope with `attribution` and `estimated`
- [ ] Suppression happens in SQL, not in Python
- [ ] No prompt or code content is collected
- [ ] The agent hook still cannot fail a developer's tool call
- [ ] N/A — this change touches none of the above

---

## Authorship

**You are the author of what you submit.** Using an AI coding agent is fine — we
build one — but the diff is your responsibility and a reviewer needs exactly one
accountable human to ask about a line of code.

Before you open this PR, check your commits and this description for:

- `Co-Authored-By: Claude` (or any other agent) trailers
- `Claude-Session:` trailers or session URLs
- `🤖 Generated with …` lines, "Assisted-by:", or any agent name
- Agent branding in the title, body or review comments

Strip them. `git log --format='%B' origin/main..HEAD | grep -Ei 'co-authored-by|claude-session|generated with'` should print nothing.

- [ ] No agent attribution in the commits, title or body
- [ ] I can explain why this change is correct and how it is structured

# Guard: a data diode for contributors

Status (2026-11-29): built and unit-tested (`tests/test_guard.py`). Not yet live on this repo until the
owner does the four steps in [Turning it on for the repo](#turning-it-on-for-the-repo).

Many people who contribute to Canopy also run it, with private data: names, hosts, addresses, memories,
exports. The guard lets data flow one way only. A Canopy install pulls from this public repo and never
pushes to it, and a contributor's push is checked against their own private terms, on their machine and
again on GitHub, without any contributor's terms being shown to anyone else.

It is the component `guard` (`components/guard/component.json`). It has no containers: it is git
configuration, two hooks, two workflows and a ruleset.

| Part | Where | What it stops |
| --- | --- | --- |
| Read-only checkout | `clients/canopy`: `init`, `up`, `update` | A push from an install, whichever machine it is on |
| Local hooks | `guard/hooks/pre-commit`, `guard/hooks/pre-push`, `guard/guard.py` | A commit or push whose added lines, messages or file names match your terms |
| `privacy / data-shape` | `.github/workflows/privacy.yml` | Files shaped like user data: exports, dumps, env files, big files, UUID-dense files |
| `privacy / terms` | `.github/workflows/privacy.yml` | A pull request matching any contributor's encrypted term list |
| Ruleset | `scripts/guard-ruleset.sh` | Merging to `main` without both checks; force-pushing or deleting `main` |
| Tripwire | `.github/workflows/guard-tripwire.yml` | Anything that got through: daily, over the whole tree and history |

## Threat model

Guarded against: accidents by honest contributors. A private name in an example, a test fixture copied
from a real store, a memory export or `secrets.env` swept up by `git add -A`, a commit message that names
a client, a push from the server checkout instead of the laptop.

Not guarded against: a contributor who means to leak, or who bypasses their own hooks (`--no-verify`,
`maintainer on` with an empty terms file). The server checks still catch their terms if their list is
committed, and other contributors' terms regardless, but a term nobody listed is not caught by anything.
Regular expressions catch what they say: `Sam Okafor` does not catch `S. Okafor`. List the variants.

Once something is public it cannot be fully recalled: forks and clones keep it. See
[security.md](security.md) for what to do then.

## A user install is read-only

`canopy init`, `canopy up` and `canopy update` mark the Canopy checkout they run from as a user install,
unless it is in maintainer mode. In its local git config (`.git/config`, nothing tracked changes):

| Setting | Value | Effect |
| --- | --- | --- |
| `remote.origin.pushurl` | `DISABLED--canopy-user-install` | `git push` has nowhere to go |
| `credential.helper` | empty | No stored GitHub credential is offered |
| `core.hooksPath` | `.git/canopy-readonly-hooks` | Its `pre-push` refuses, naming `canopy maintainer on` |

The first time, it prints a note once. What the checkout had before (a push URL, a credential helper, a
hooks folder) is kept in `canopy.savedPushurl`, `canopy.savedCredentialHelper` and `canopy.savedHooksPath`,
for maintainer mode to restore. Fetching still works: the repo is public.

## Your terms

Your terms are yours alone, and live in your overlay or agent data, never in this repo:

- default: `$CANOPY_AGENT_DATA/guard/terms.txt`; with `CANOPY_OVERLAY` set, `guard/terms.txt` in the
  overlay clone;
- override: `CANOPY_GUARD_TERMS=/path/to/terms.txt`.

One case-insensitive extended regular expression per line (Python `re`, which reads ERE), `#` for
comments. Start from `examples/overlay/guard/terms.txt.example`, whose entries are made up. List people,
places, hostnames, internal domains, IP ranges, email addresses, account names: whatever would identify
you or your deployment.

## Maintainer mode

```bash
canopy maintainer status      # which mode, push URL, credential helper, hooks, terms file
canopy maintainer on          # refuses unless your terms file exists and parses
canopy maintainer off         # back to read-only
```

`on` restores the push URL and credential helper the checkout had, sets `core.hooksPath` to the shipped
`guard/hooks/`, records the terms file in `canopy.guardTerms` and sets `canopy.maintainer=true`. A hooks
folder the checkout already had is kept and chained: the shipped hooks run first, then yours
(`canopy.chainHooksPath`).

Then:

- `pre-commit` scans the staged added lines and new file names;
- `pre-push` scans every commit being pushed: added lines, commit message lines and new file names.
  It refuses outside maintainer mode, and when the terms file is missing;
- a match refuses the commit or push, and shows the matching line. It is your machine, so only you see it.

`guard/guard.py scan BASE HEAD` runs the same check by hand, for example `scan origin/main HEAD`. Never use
`--no-verify` to get past a match: fix the commit instead (`git commit --amend`, `git rebase -i`).

## Encrypted term lists: the server check

Local hooks only protect the machine they are on. The `terms` job checks every pull request, on GitHub,
against every contributor's list, so your terms protect you even when a push comes from somewhere else, and
protect you from other contributors' pull requests too.

```bash
canopy guard encrypt-terms              # your login from `gh`; or --login NAME
git add guard/terms/<login>.age && git commit -m "guard: my term list" && gh pr create
```

`encrypt-terms` encrypts your terms file with [age](https://age-encryption.org) to the repo's public key in
`guard/recipient.txt`, as ASCII armour. Re-run it and open another pull request whenever your terms change.

### Why encrypted, not hashed

A hash list looks private and is not. Names, places and hostnames are low-entropy: a dictionary of common
first and last names, street names or `<word>-nas` hostnames is small, and every guess can be checked
against a public list of unsalted hashes offline, in seconds. A salt or slow hash does not help when the
salt is public, as it must be for CI to compare. Hashes also cannot express a regular expression. Encryption
reveals nothing without the key.

### The trust model

- Whoever holds the private repo key can decrypt **every** list. That is the repo owner, and anyone they give
  the key or the `GUARD_AGE_KEY` secret to. Committing your list means trusting them with your terms.
- GitHub can read Actions secrets in principle, as with any secret.
- Contributors cannot read each other's lists, and nor can the public. CI prints only
  `guard: match in <file>:<line> at <commit> (list N)`, or `commit message` / `a file name` in place of a
  path. List numbers follow the sorted file names in `guard/terms/`, so a list number tells you whose list
  matched only if you also read the folder: that much is public by design.
- The `terms` job runs the scanner and reads the lists from the **base branch**, not the pull request, so a
  pull request cannot change the code that holds the key, or delete a list to pass.
- With no lists committed, `terms` passes and says so: there is nothing to check against.

### The repo key

The repo owner, once:

```bash
age-keygen -o guard-key.txt                       # prints "Public key: age1..."
# put the age1... line in guard/recipient.txt, in a pull request
gh secret set GUARD_AGE_KEY < guard-key.txt       # Actions secret: the private key
# keep guard-key.txt in a password manager, then delete the local copy
```

Until `guard/recipient.txt` has a recipient, `encrypt-terms` refuses. To rotate the key: generate a new
one, update the recipient and the secret, and ask every contributor to re-run `encrypt-terms`, since old
lists are encrypted to the old key.

## The `data-shape` check

No secrets, so it runs on forks too. It fails on any file, added or changed by any commit of the pull
request, that is:

| Rule | Allowed only in |
| --- | --- |
| `*.jsonl` | `tests/fixtures/` |
| `*.dump`, `*.sql.gz`, anything under a `memory-export/` folder | nowhere |
| a file named `.env`, `secrets.env` or `settings.env` | `examples/` |
| over 1 MiB | `docs/brand/`, `docs/diagrams/`, `docs/demos/`, up to 5 MiB |
| 20 or more UUIDs | `tests/fixtures/` |

The rules and allowlists are at the top of `guard/guard.py`. Keep them explicit and small: widen one in the
same pull request that needs it, with the reason.

## Pull requests from forks

A `pull_request` run from a fork gets no secrets, and "Approve and run" for a first-time contributor does not
change that. So with lists committed, `terms` fails on a fork's pull request with
"needs a maintainer-approved run" instead of passing unchecked. The workflow never uses
`pull_request_target`, which would run with secrets in the context of untrusted code.

A maintainer approves it by running it from a branch of this repo:

```bash
gh pr checkout <N>                                 # read the diff first
git push origin HEAD:refs/heads/contrib/<N>        # through your own guard hooks
gh pr create --head contrib/<N> --title "<title> (from #<N>)" --body "Carries #<N>."
```

The new pull request has the same commits and authors, and runs `terms` with the secret. Merge it, and
close the fork's pull request with a link to it.

Pull requests opened by a workflow with `GITHUB_TOKEN`, such as `mcpjungle-watch.yml`'s, do not trigger
workflows, so the required checks never run on them. Push an empty commit to the branch from your own
checkout, or close and reopen the pull request, to start them.

## Turning it on for the repo

The owner, once:

1. Generate the repo key and set `GUARD_AGE_KEY` ([The repo key](#the-repo-key)).
2. Commit your own encrypted list: `canopy maintainer on`, then `canopy guard encrypt-terms`.
3. Run `scripts/guard-ruleset.sh`: `main` then needs a pull request with `data-shape` and `terms` passing,
   and cannot be force-pushed or deleted. CI's release tags are unaffected: the ruleset targets the branch
   only, and the `tag` job pushes tags.
4. Turn on GitHub secret scanning push protection (Settings, Code security), for credentials, which the
   guard does not look for. `ci.yml`'s `secrets` job runs gitleaks too.

## The tripwire

`.github/workflows/guard-tripwire.yml` runs daily and on demand. It scans every commit on every branch and
tag (added lines, commit messages, file names) against the decrypted lists, and every file ever added
against the data-shape rules. On a hit, or when it cannot decrypt the lists, it opens the issue
"guard: possible private data", or updates the open one. The issue holds commit, path and list number or
rule only. It does not see pull request refs that were never merged. Then follow [security.md](security.md).

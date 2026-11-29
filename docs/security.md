# Security: when private data reaches this repo

This repo is public. If private data lands in it (a name, a host, an address, a memory export, a
credential), treat it as already copied: anyone may have cloned, forked or cached it in the minutes since.
The [guard](guard.md) exists to stop that happening; this is the playbook for when it happens anyway,
whether the tripwire issue "guard: possible private data", a contributor or a stranger reports it.

Work through the steps in order. Do not discuss the content in public issues, pull requests or commit
messages: refer to commit SHAs and paths only.

## 1. Stop

- Pause merges: no more pushes to `main` until this is done.
- If a credential is involved, go to step 5 first: rotation is the only step that fully works.
- Note the commit SHAs, paths, the pull request number and when the data first became public.

## 2. Revert

Remove the data from the tip of every branch and tag that has it, in a pull request whose title and
message say "remove private data" and nothing about what it was. This stops new clones getting it from
the current tree. It is not enough on its own: the history still has it.

## 3. Rewrite history and force-push

With [git-filter-repo](https://github.com/newren/git-filter-repo), on a fresh mirror clone:

```bash
git clone --mirror https://github.com/<owner>/<repo>.git && cd <repo>.git
git filter-repo --invert-paths --path <path>            # a whole file
git filter-repo --replace-text ../replacements.txt      # or text: lines of `literal==>REMOVED`
```

Keep `replacements.txt` outside the repo, and delete it afterwards. Then:

- temporarily allow force-pushes to `main` (disable the `guard: main` ruleset, or set it to evaluate);
- `git push --force --mirror` (every branch and tag; tags CI made are rewritten too, so re-run
  `release.yml` for any release image whose commit changed, or accept that the image keeps its old commit);
- turn the ruleset back on: `scripts/guard-ruleset.sh`;
- tell every contributor to re-clone, or `git fetch && git reset --hard origin/main` on each branch: an old
  clone pushed back would restore the data.

## 4. Ask GitHub to purge cached views and pull request refs

A force-push does not remove the old commits from GitHub: they stay reachable by SHA, in pull request refs
(`refs/pull/<N>/head`), in cached diffs and in the network of forks. Open a request with
[GitHub Support](https://support.github.com/contact) ("Remove sensitive data") giving the repo, the affected
SHAs and pull request numbers, and ask them to run garbage collection and remove cached views and pull
request refs. GitHub's own guide: "Removing sensitive data from a repository".

**Forks cannot be recalled.** A fork made before the rewrite keeps the data and is its owner's repo. You may
ask its owner to delete it; GitHub Support acts on a fork only in limited cases (for example a DMCA notice
for content you own). Assume the data is public for good.

## 5. Rotate secrets

Any credential that was exposed, even briefly, is compromised: revoke and replace it at its issuer
(API keys, tokens, passwords, SSH or age keys, the `GUARD_AGE_KEY` repo key if a list or the key leaked).
Removing it from history does not make it safe again. Check the issuer's logs for use since the exposure.

## 6. Notify

- The people whose data it was, plainly: what was exposed, for how long, what has been done, what cannot be
  undone (forks, clones).
- Contributors: re-clone, and add the missed term to their terms file (`canopy guard encrypt-terms` again), so
  the guard catches it next time.
- Where the law requires it (personal data under GDPR and similar), the regulator, within its deadline.

## 7. Learn

Write down, without the content, what got through and why: which rule or list should have caught it. Add the
term or the rule in a pull request, and run the tripwire (`gh workflow run guard-tripwire.yml`) to confirm
nothing else matches.

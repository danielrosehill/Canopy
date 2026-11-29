#!/usr/bin/env python3
"""Canopy guard: keeps a contributor's private terms, and files shaped like user data, out of this repo.
Python standard library only, plus the `age` binary for the encrypted lists. See docs/guard.md.

Local (the contributor's own terms file; matches are shown, since only the contributor sees them):

    guard.py pre-commit                  the staged added lines. The pre-commit hook
    guard.py pre-push REMOTE URL < refs  added lines and messages of the commits being pushed. The pre-push hook
    guard.py scan BASE HEAD              the same check for the commits BASE..HEAD, by hand
    guard.py encrypt-terms --terms FILE --recipients FILE --out FILE

CI (public logs: locations and list numbers only, never a term, a matched line or a decrypted list):

    guard.py ci-terms --base SHA --head SHA [--lists DIR] [--plain]
    guard.py data-shape (--base SHA --head SHA | --tree | --history) [--json]
    guard.py tripwire [--lists DIR] [--plain] [--markdown]   whole history and tree, as JSON or an issue body

    --lists   default guard/terms. Its *.age files are decrypted with the key in $GUARD_AGE_KEY.
    --plain   read *.txt lists unencrypted instead: for tests and dry runs only.

    CANOPY_GUARD_TERMS   the terms file. Else git config canopy.guardTerms, which `canopy maintainer on`
                         sets, else $CANOPY_AGENT_DATA/guard/terms.txt, else ~/canopy/agent-data/guard/terms.txt
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Iterator, NamedTuple

ZERO = "0" * 40
UUID = re.compile(rb"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
FIX_NEEDS_APPROVAL = ("guard: GUARD_AGE_KEY is not available to this run (a pull request from a fork gets no "
                      "secrets): it needs a maintainer-approved run. See docs/guard.md#pull-requests-from-forks")

# --- data-shape rules. Keep the allowlists explicit and small -------------------------------------------
SIZE_CAP = 1024 * 1024                  # any file over 1 MiB fails ...
LARGE_OK = ("docs/brand/*", "docs/diagrams/*", "docs/demos/*")   # ... except artwork here,
LARGE_CAP = 5 * 1024 * 1024             # which may reach 5 MiB
UUID_MAX = 20                           # a file with this many UUIDs looks like exported records
JSONL_OK = ("tests/fixtures/*",)
UUID_OK = ("tests/fixtures/*",)
ENV_NAMES = (".env", "secrets.env", "settings.env")
ENV_OK = ("examples/*",)


class Hit(NamedTuple):
    commit: str      # "" for the index
    path: str        # "" for a commit message
    line: int        # the line of the file or message; -1 for a file name
    text: str        # the matching text. Never printed in CI
    list_no: int     # 1-based


def git(*args: str, stdin: bytes | None = None, check: bool = True) -> bytes:
    done = subprocess.run(["git", "-c", "core.quotePath=false", *args], input=stdin, capture_output=True)
    if check and done.returncode:
        raise RuntimeError(f"git {args[0]} failed with exit {done.returncode}")
    return done.stdout


# --- terms ---------------------------------------------------------------------------------------------

def parse_terms(text: str) -> list[re.Pattern]:
    """One case-insensitive extended regex per line; blank lines and `#` comments are skipped. The error
    names the line, not the pattern, so it is safe in a public log."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            out.append(re.compile(line, re.IGNORECASE))
        except re.error:
            raise ValueError(f"line {n} is not a valid regular expression") from None
    return out


def terms_path() -> Path:
    if os.environ.get("CANOPY_GUARD_TERMS"):
        return Path(os.environ["CANOPY_GUARD_TERMS"]).expanduser()
    configured = git("config", "--get", "canopy.guardTerms", check=False).decode().strip()
    if configured:
        return Path(configured).expanduser()
    agent = os.environ.get("CANOPY_AGENT_DATA") or "~/canopy/agent-data"
    return Path(agent).expanduser() / "guard" / "terms.txt"


def first_match(lists: list[list[re.Pattern]], text: str) -> int:
    """The 1-based number of the first list with a pattern matching text, or 0."""
    for i, patterns in enumerate(lists, 1):
        if any(p.search(text) for p in patterns):
            return i
    return 0


# --- what a commit adds ----------------------------------------------------------------------------------

DIFF_OPTS = ("--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def added_lines(diff: str) -> Iterator[tuple[str, int, str]]:
    """(path, line number in the new file, text) for each added line of a `-U0` unified diff."""
    path, line, header = "", 0, False
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            path, line, header = "", 0, True
        elif header and raw.startswith("+++ "):   # only in the header: an added "++ x" is "+++ x" too
            path = raw[4:]
            path = path[2:] if path.startswith("b/") else ("" if path == "/dev/null" else path)
        elif raw.startswith("@@"):
            header = False
            m = HUNK.match(raw)
            line = int(m.group(1)) if m else 0
        elif header:
            continue
        elif raw.startswith("+") and path:
            yield path, line, raw[1:]
            line += 1
        elif raw.startswith(" "):
            line += 1


def added_paths(commit: str) -> list[str]:
    out = git("diff-tree", "-z", "-r", "-m", "--first-parent", "--root", "--no-commit-id", "--name-only",
              "--diff-filter=AR", commit).decode("utf-8", "replace")
    return [p for p in out.split("\0") if p]


def commit_items(commit: str) -> Iterator[tuple[str, int, str]]:
    """What one commit adds: (path, line, text) per added line, ("", line, text) per message line, and
    (path, -1, path) for each new path, since a file name can carry a term too."""
    message = git("log", "-1", "--format=%B", commit).decode("utf-8", "replace")
    for n, text in enumerate(message.splitlines(), 1):
        yield "", n, text
    diff = git("diff-tree", "-p", "-U0", *DIFF_OPTS, "-m", "--first-parent", "--root",
               "--no-commit-id", commit).decode("utf-8", "replace")
    yield from added_lines(diff)
    for p in added_paths(commit):
        yield p, -1, p


def staged_items() -> Iterator[tuple[str, int, str]]:
    diff = git("diff", "--cached", "-U0", *DIFF_OPTS).decode("utf-8", "replace")
    yield from added_lines(diff)
    names = git("diff", "--cached", "-z", "--name-only", "--diff-filter=AR").decode("utf-8", "replace")
    for p in names.split("\0"):
        if p:
            yield p, -1, p


def scan(lists: list[list[re.Pattern]], commits: Iterable[str], staged: bool = False) -> list[Hit]:
    hits, seen = [], set()
    sources = [("", staged_items())] if staged else []
    sources += [(c, commit_items(c)) for c in commits]
    for commit, items in sources:
        for path, line, text in items:
            n = first_match(lists, text)
            key = (commit, path, line, n)
            if n and key not in seen:
                seen.add(key)
                hits.append(Hit(commit, path, line, text, n))
    return hits


def rev_list(*args: str) -> list[str]:
    return git("rev-list", *args).decode().split()


def pushed_commits(refs: str) -> list[str]:
    """The commits a push sends, from the lines git gives pre-push: local_ref local_sha remote_ref remote_sha."""
    out: list[str] = []
    for row in refs.splitlines():
        parts = row.split()
        if len(parts) != 4 or parts[1] == ZERO:   # a deletion sends nothing
            continue
        local, remote = parts[1], parts[3]
        known = remote != ZERO and not subprocess.run(["git", "cat-file", "-e", f"{remote}^{{commit}}"],
                                                      capture_output=True).returncode
        new = rev_list(f"{remote}..{local}") if known else rev_list(local, "--not", "--remotes")
        out += [c for c in new if c not in out]
    return out


# --- local output: the contributor sees the match ----------------------------------------------------------

def where(h: Hit) -> str:
    at = f" in {h.commit[:12]}" if h.commit else ""
    if not h.path:
        return f"line {h.line} of the commit message{at}"
    if h.line < 0:
        return f"the file name {h.path}{at}"
    return f"{h.path}:{h.line}{at}"


def report_local(hits: list[Hit], terms: Path, what: str) -> int:
    if not hits:
        return 0
    print(f"guard: {what} refused. These match a term in {terms}:", file=sys.stderr)
    for h in hits[:50]:
        print(f"  {where(h)}: {h.text[:200]}", file=sys.stderr)
    if len(hits) > 50:
        print(f"  ... and {len(hits) - 50} more", file=sys.stderr)
    print("Remove them (a commit message: `git commit --amend`; an older commit: `git rebase -i`). "
          "Never bypass with --no-verify: see docs/guard.md.", file=sys.stderr)
    return 1


def local_lists() -> tuple[Path, list[list[re.Pattern]]] | None:
    path = terms_path()
    if not path.is_file():
        return None
    try:
        return path, [parse_terms(path.read_text())]
    except ValueError as e:
        sys.exit(f"guard: {path}: {e}")


def maintainer() -> bool:
    return git("config", "--bool", "--get", "canopy.maintainer", check=False).decode().strip() == "true"


def chain(hook: str, args: list[str], stdin: bytes | None) -> int:
    """Run the hook of the same name in the hooks folder this checkout had before (canopy.chainHooksPath)."""
    folder = git("config", "--get", "canopy.chainHooksPath", check=False).decode().strip()
    nxt = Path(folder).expanduser() / hook if folder else None
    if not nxt or not nxt.is_file() or not os.access(nxt, os.X_OK):
        return 0
    return subprocess.run([str(nxt), *args], input=stdin).returncode


def cmd_pre_commit(args: list[str]) -> int:
    found = local_lists()
    if found is None:
        if maintainer():
            print(f"guard: commit refused: maintainer mode needs the terms file {terms_path()}. "
                  "Create it, or `canopy maintainer off` (docs/guard.md).", file=sys.stderr)
            return 1
        return chain("pre-commit", args, None)
    path, lists = found
    return report_local(scan(lists, [], staged=True), path, "commit") or chain("pre-commit", args, None)


def cmd_pre_push(args: list[str]) -> int:
    refs = sys.stdin.buffer.read()
    if not maintainer():
        print("guard: push refused: this checkout is not in maintainer mode. `canopy maintainer on` "
              "(docs/guard.md).", file=sys.stderr)
        return 1
    found = local_lists()
    if found is None:
        print(f"guard: push refused: no terms file at {terms_path()} (docs/guard.md).", file=sys.stderr)
        return 1
    path, lists = found
    hits = scan(lists, pushed_commits(refs.decode()))
    return report_local(hits, path, "push") or chain("pre-push", args, refs)


def cmd_scan(args: list[str]) -> int:
    found = local_lists()
    if found is None:
        sys.exit(f"guard: no terms file at {terms_path()}")
    path, lists = found
    hits = scan(lists, rev_list(f"{args[0]}..{args[1]}"))
    if not hits:
        print("guard: nothing matches")
    return report_local(hits, path, "the range is")


# --- encrypted lists ---------------------------------------------------------------------------------------

def recipients(path: Path) -> list[str]:
    lines = [ln.strip() for ln in path.read_text().splitlines()] if path.is_file() else []
    return [ln for ln in lines if ln.startswith("age1")]


def cmd_encrypt(args: argparse.Namespace) -> int:
    if not shutil.which("age"):
        sys.exit("guard: needs `age` (https://age-encryption.org), for example `apt install age`")
    terms = Path(args.terms).expanduser()
    if not terms.is_file():
        sys.exit(f"guard: no terms file at {terms}")
    try:
        parse_terms(terms.read_text())
    except ValueError as e:
        sys.exit(f"guard: {terms}: {e}")
    rec = recipients(Path(args.recipients))
    if not rec:
        sys.exit(f"guard: {args.recipients} has no age recipient yet. The repo owner adds one: "
                 "docs/guard.md#the-repo-key")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["age", "--encrypt", "--armor", *[a for r in rec for a in ("-r", r)], "-o", str(out), str(terms)]
    if subprocess.run(cmd).returncode:
        sys.exit("guard: age failed")
    print(f"wrote {out}. Commit it in a pull request; only the holder of the repo key can read it.")
    return 0


def load_lists(folder: Path, plain: bool) -> list[list[re.Pattern]]:
    """Each list, decrypted in memory. Errors name the list number only."""
    files = sorted(folder.glob("*.txt" if plain else "*.age"))
    if not files:   # nothing to decrypt, so no key is needed: there is no term to check against
        return []
    if plain:
        texts = [f.read_text() for f in files]
    else:
        key = os.environ.get("GUARD_AGE_KEY", "").strip()
        if not key:
            raise SystemExit(FIX_NEEDS_APPROVAL)
        if not shutil.which("age"):
            raise SystemExit("guard: `age` is not installed on this runner")
        texts = []
        with tempfile.TemporaryDirectory() as tmp:
            keyfile = Path(tmp) / "key"
            keyfile.touch(0o600)
            keyfile.write_text(key + "\n")
            for n, f in enumerate(files, 1):
                done = subprocess.run(["age", "--decrypt", "-i", str(keyfile), str(f)], capture_output=True)
                if done.returncode:
                    raise SystemExit(f"guard: list {n} could not be decrypted with GUARD_AGE_KEY")
                texts.append(done.stdout.decode("utf-8", "replace"))
    lists = []
    for n, text in enumerate(texts, 1):
        try:
            lists.append(parse_terms(text))
        except ValueError as e:
            raise SystemExit(f"guard: list {n}: {e}") from None
    return lists


def public_where(h: Hit) -> str:
    """A location fit for a public log: no term, no line text, no file name that matched."""
    at = f" at {h.commit[:12]}" if h.commit else ""
    if not h.path:
        return f"commit message{at}"
    if h.line < 0:
        return f"a file name{at}"
    return f"{h.path}:{h.line}{at}"


def cmd_ci_terms(args: argparse.Namespace) -> int:
    lists = load_lists(Path(args.lists), args.plain)
    print(f"guard: {len(lists)} term list(s) in {args.lists}")
    if not lists:
        print("guard: no term lists committed yet, so there is nothing to check against")
        return 0
    commits = rev_list(f"{args.base}..{args.head}") if args.base and args.base != ZERO else [args.head]
    hits = scan(lists, commits)
    for h in hits:
        print(f"guard: match in {public_where(h)} (list {h.list_no})")
    print(f"guard: {len(hits)} match(es) in {len(commits)} commit(s)")
    return 1 if hits else 0


# --- data shape --------------------------------------------------------------------------------------------

def under(path: str, globs: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(path, g) for g in globs)


def shape_rules(path: str, size: int, content: bytes | None) -> list[str]:
    """Why a file looks like user data, if it does. content is None when the file is too big to read."""
    name = path.rsplit("/", 1)[-1]
    why = []
    if name.endswith(".jsonl") and not under(path, JSONL_OK):
        why.append("a .jsonl file outside tests/fixtures/")
    if name.endswith((".dump", ".sql.gz")):
        why.append("a database dump")
    if "memory-export" in path.split("/"):
        why.append("a memory export")
    if name in ENV_NAMES and not under(path, ENV_OK):
        why.append(f"a {name} outside examples/")
    cap = LARGE_CAP if under(path, LARGE_OK) else SIZE_CAP
    if size > cap:
        why.append(f"{size} bytes, over the {cap} byte cap")
    if content is not None and not under(path, UUID_OK) and len(UUID.findall(content)) >= UUID_MAX:
        why.append(f"{UUID_MAX} or more UUIDs, like exported records")
    return why


def blobs_added(commits: Iterable[str]) -> Iterator[tuple[str, str, str]]:
    """(commit, path, blob) for each file a commit adds or changes."""
    for c in commits:
        raw = git("diff-tree", "-z", "-r", "-m", "--first-parent", "--root", "--no-commit-id",
                  "--diff-filter=ACMR", c).decode("utf-8", "replace").split("\0")
        i = 0
        while i < len(raw) - 1:
            meta = raw[i].split()
            if not meta:
                i += 1
                continue
            status = meta[-1]
            path = raw[i + 2] if status[:1] in "RC" else raw[i + 1]
            i += 3 if status[:1] in "RC" else 2
            if meta[1] != "160000":   # not a submodule
                yield c, path, meta[3]


def blobs_in_tree(rev: str = "HEAD") -> Iterator[tuple[str, str, str]]:
    for entry in git("ls-tree", "-r", "-z", rev).decode("utf-8", "replace").split("\0"):
        if entry and "\t" in entry:
            meta, path = entry.split("\t", 1)
            mode, kind, blob = meta.split()
            if kind == "blob":
                yield "", path, blob


def shape_findings(items: Iterable[tuple[str, str, str]]) -> list[dict]:
    items = list(items)
    sizes: dict[str, int] = {}
    blobs = sorted({b for _, _, b in items})
    if blobs:
        for row in git("cat-file", "--batch-check=%(objectname) %(objectsize)",
                       stdin="\n".join(blobs).encode() + b"\n").decode().splitlines():
            sha, size = row.split()
            sizes[sha] = int(size)
    out, seen = [], set()
    for commit, path, blob in items:
        if (path, blob) in seen:
            continue
        seen.add((path, blob))
        size = sizes.get(blob, 0)
        content = git("cat-file", "blob", blob) if size <= LARGE_CAP else None
        for why in shape_rules(path, size, content):
            out.append({"commit": commit, "path": path, "rule": why})
    return out


def cmd_data_shape(args: argparse.Namespace) -> int:
    if args.tree:
        items = blobs_in_tree()
    elif args.history:
        items = blobs_added(rev_list("--all"))
    else:
        base = args.base if args.base and args.base != ZERO else None
        items = blobs_added(rev_list(f"{base}..{args.head}")) if base else blobs_in_tree(args.head)
    found = shape_findings(items)
    if args.json:
        print(json.dumps(found, indent=2))
    else:
        for f in found:
            at = f" at {f['commit'][:12]}" if f["commit"] else ""
            print(f"data-shape: {f['path']}{at}: {f['rule']}")
        print(f"data-shape: {len(found)} problem(s). Allowlists and caps: guard/guard.py, docs/guard.md")
    return 1 if found else 0


def cmd_tripwire(args: argparse.Namespace) -> int:
    """Everything, for the daily tripwire: JSON on stdout, holding commit, path and list or rule only."""
    findings: list[dict] = []
    error = ""
    try:
        lists = load_lists(Path(args.lists), args.plain)
    except SystemExit as e:
        lists, error = [], str(e)
    commits = rev_list("--all")
    for h in scan(lists, commits) if lists else []:
        path = "(commit message)" if not h.path else "(a file name)" if h.line < 0 else h.path
        findings.append({"kind": "term", "commit": h.commit, "path": path, "list": h.list_no})
    tree = shape_findings(blobs_in_tree()) if git("rev-parse", "--verify", "-q", "HEAD", check=False) else []
    for f in shape_findings(blobs_added(commits)) + tree:
        findings.append({"kind": "data-shape", **f})
    result = {"findings": findings, "error": error, "commits": len(commits), "lists": len(lists)}
    print(markdown(result) if args.markdown else json.dumps(result))
    return 1 if findings or error else 0


def markdown(result: dict) -> str:
    """The tripwire issue body: commit, path and list number or rule. Never content."""
    rows = ["The daily guard tripwire (`.github/workflows/guard-tripwire.yml`) found the following in this "
            "repo's history or tree. Locations only: check each one locally with your own terms "
            "(`guard/guard.py scan`), and follow [docs/security.md](../blob/main/docs/security.md) if it is real.",
            "", f"Commits scanned: {result['commits']}. Term lists: {result['lists']}.", ""]
    if result["error"]:
        rows += [f"**Could not check the term lists:** {result['error']}", ""]
    if result["findings"]:
        rows += ["| Kind | Commit | Path | List or rule |", "| --- | --- | --- | --- |"]
        for f in result["findings"]:
            what = f"list {f['list']}" if f["kind"] == "term" else f["rule"]
            rows.append(f"| {f['kind']} | {f['commit'][:12] or 'tree'} | `{f['path']}` | {what} |")
    return "\n".join(rows) + "\n"


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "pre-commit":
        return cmd_pre_commit(rest)
    if cmd == "pre-push":
        return cmd_pre_push(rest)
    if cmd == "scan" and len(rest) == 2:
        return cmd_scan(rest)
    p = argparse.ArgumentParser(prog=f"guard.py {cmd}")
    if cmd == "encrypt-terms":
        p.add_argument("--terms", required=True)
        p.add_argument("--recipients", required=True)
        p.add_argument("--out", required=True)
        return cmd_encrypt(p.parse_args(rest))
    if cmd in ("ci-terms", "tripwire"):
        p.add_argument("--lists", default="guard/terms")
        p.add_argument("--plain", action="store_true")
        if cmd == "ci-terms":
            p.add_argument("--base", default="")
            p.add_argument("--head", required=True)
        else:
            p.add_argument("--markdown", action="store_true")
        a = p.parse_args(rest)
        try:
            return cmd_ci_terms(a) if cmd == "ci-terms" else cmd_tripwire(a)
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001 - a traceback could quote a decrypted term
            print(f"guard: {cmd} failed: {type(e).__name__}", file=sys.stderr)
            return 2
    if cmd == "data-shape":
        p.add_argument("--base", default="")
        p.add_argument("--head", default="HEAD")
        p.add_argument("--tree", action="store_true")
        p.add_argument("--history", action="store_true")
        p.add_argument("--json", action="store_true")
        return cmd_data_shape(p.parse_args(rest))
    sys.exit(f"guard: unknown command {cmd}\n{__doc__}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

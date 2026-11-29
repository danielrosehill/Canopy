"""The guard (docs/guard.md): term matching, the local hooks, the CI checks that must not print what they
match, the data-shape rules, and read-only checkouts with maintainer mode. Every term here is made up."""
import importlib.machinery
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
GUARD = ROOT / "guard" / "guard.py"
ZERO = "0" * 40
TERMS = "# made-up terms\nSam Okafor\nkestrel[- ]locks\n\\bbriar lane\\b\n"
SECRET_WORDS = ("okafor", "kestrel", "briar")


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


g = load("canopy_guard_test", GUARD)
cli = load("canopy_cli_guard", ROOT / "clients" / "canopy")


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    """No global or system git config (a hooksPath there would change what runs), and a fixed identity."""
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k, v in (("GIT_AUTHOR_NAME", "Test"), ("GIT_AUTHOR_EMAIL", "test@example.org"),
                 ("GIT_COMMITTER_NAME", "Test"), ("GIT_COMMITTER_EMAIL", "test@example.org")):
        monkeypatch.setenv(k, v)
    for k in ("CANOPY_GUARD_NO_MARK", "CANOPY_GUARD_TERMS", "GUARD_AGE_KEY", "CANOPY_OVERLAY", "CANOPY_IN_CLI"):
        monkeypatch.delenv(k, raising=False)


def sh(cwd, *cmd, stdin=None, check=True, env=None):
    done = subprocess.run(cmd, cwd=cwd, input=stdin, capture_output=True, text=True, env=env)
    if check and done.returncode:
        raise AssertionError(f"{cmd}: {done.stderr}")
    return done


def guard(cwd, *args, stdin=None, env=None):
    return sh(cwd, sys.executable, str(GUARD), *args, stdin=stdin, check=False, env=env)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    sh(r, "git", "init", "-q", "-b", "main")
    (r / "README.md").write_text("hello\n")
    sh(r, "git", "add", "-A")
    sh(r, "git", "commit", "-q", "-m", "first")
    return r


def commit(r, path, text, message="change"):
    (r / path).parent.mkdir(parents=True, exist_ok=True)
    (r / path).write_text(text)
    sh(r, "git", "add", "-A")
    sh(r, "git", "commit", "-q", "-m", message)
    return sh(r, "git", "rev-parse", "HEAD").stdout.strip()


def head(r, rev="HEAD"):
    return sh(r, "git", "rev-parse", rev).stdout.strip()


@pytest.fixture
def terms(tmp_path, monkeypatch):
    f = tmp_path / "terms.txt"
    f.write_text(TERMS)
    monkeypatch.setenv("CANOPY_GUARD_TERMS", str(f))
    return f


# --- terms and diffs -------------------------------------------------------------------------------------

def test_terms_are_case_insensitive_regexes_with_comments():
    pats = g.parse_terms(TERMS)
    assert len(pats) == 3
    assert g.first_match([pats], "met SAM OKAFOR today") == 1
    assert g.first_match([pats], "Kestrel-Locks ltd") == 1
    assert g.first_match([pats], "briarlanes") == 0
    assert g.first_match([[], pats], "briar lane") == 2


def test_a_bad_regex_names_the_line_not_the_pattern():
    with pytest.raises(ValueError) as e:
        g.parse_terms("ok\nkestrel(locks\n")
    assert "line 2" in str(e.value) and "kestrel" not in str(e.value)


def test_added_lines_and_their_numbers():
    diff = ("diff --git a/x.md b/x.md\n--- a/x.md\n+++ b/x.md\n@@ -3,0 +4,2 @@\n+one\n++++ not a header\n"
            "diff --git a/y b/y\nnew file mode 100644\n--- /dev/null\n+++ b/y\n@@ -0,0 +1 @@\n+two\n")
    assert list(g.added_lines(diff)) == [("x.md", 4, "one"), ("x.md", 5, "+++ not a header"), ("y", 1, "two")]


# --- local hooks: the contributor sees the match -------------------------------------------------------------

def test_pre_commit_refuses_a_staged_term_and_shows_it(repo, terms):
    (repo / "notes.md").write_text("fine\nCall Sam Okafor\n")
    sh(repo, "git", "add", "notes.md")
    done = guard(repo, "pre-commit")
    assert done.returncode == 1 and "notes.md:2" in done.stderr and "Call Sam Okafor" in done.stderr


def test_pre_commit_passes_clean_lines_and_catches_a_file_name(repo, terms):
    (repo / "clean.md").write_text("nothing private\n")
    sh(repo, "git", "add", "clean.md")
    assert guard(repo, "pre-commit").returncode == 0
    (repo / "kestrel-locks.txt").write_text("x\n")
    sh(repo, "git", "add", "-A")
    done = guard(repo, "pre-commit")
    assert done.returncode == 1 and "file name kestrel-locks.txt" in done.stderr


def test_pre_push_scans_added_lines_and_messages(repo, terms):
    sh(repo, "git", "config", "canopy.maintainer", "true")
    base = head(repo)
    c1 = commit(repo, "a.md", "clean\n", "a clean change")
    refs = f"refs/heads/main {c1} refs/heads/main {base}\n"
    assert guard(repo, "pre-push", "origin", "url", stdin=refs).returncode == 0
    c2 = commit(repo, "b.md", "also clean\n", "visit Briar Lane on Monday")
    refs = f"refs/heads/main {c2} refs/heads/main {base}\n"
    done = guard(repo, "pre-push", "origin", "url", stdin=refs)
    assert done.returncode == 1 and "commit message" in done.stderr and "Briar Lane" in done.stderr
    c3 = commit(repo, "c.md", "kestrel locks\n")
    done = guard(repo, "pre-push", "origin", "url", stdin=f"refs/heads/x {c3} refs/heads/x {ZERO}\n")
    assert done.returncode == 1 and "c.md:1" in done.stderr   # a new branch: everything not on a remote


def test_pre_push_refuses_outside_maintainer_mode_and_without_terms(repo, terms, tmp_path, monkeypatch):
    c = commit(repo, "a.md", "clean\n")
    refs = f"refs/heads/main {c} refs/heads/main {ZERO}\n"
    assert "not in maintainer mode" in guard(repo, "pre-push", "o", "u", stdin=refs).stderr
    sh(repo, "git", "config", "canopy.maintainer", "true")
    monkeypatch.setenv("CANOPY_GUARD_TERMS", str(tmp_path / "missing.txt"))
    done = guard(repo, "pre-push", "o", "u", stdin=refs)
    assert done.returncode == 1 and "no terms file" in done.stderr


# --- CI: locations and list numbers only ---------------------------------------------------------------------

def assert_quiet(text):
    low = text.lower()
    for w in SECRET_WORDS:
        assert w not in low, f"the output names a term: {w}"
    assert "nothing private" not in low


def test_ci_terms_prints_locations_never_terms_or_lines(repo, tmp_path):
    lists = tmp_path / "lists"
    lists.mkdir()
    (lists / "a.txt").write_text("unrelated\n")
    (lists / "b.txt").write_text(TERMS)
    base = head(repo)
    commit(repo, "docs/notes.md", "nothing private\nnothing private, then Sam Okafor\n", "notes")
    commit(repo, "x.md", "clean\n", "meet at briar lane")
    commit(repo, "kestrel-locks.md", "clean too\n", "a file")
    done = guard(repo, "ci-terms", "--base", base, "--head", "HEAD", "--lists", str(lists), "--plain")
    out = done.stdout + done.stderr
    assert done.returncode == 1
    assert "guard: match in docs/notes.md:2" in out and "(list 2)" in out
    assert "commit message" in out and "a file name" in out
    assert_quiet(out)


def test_ci_terms_passes_a_clean_range(repo, tmp_path):
    lists = tmp_path / "lists"
    lists.mkdir()
    (lists / "a.txt").write_text(TERMS)
    base = head(repo)
    commit(repo, "x.md", "clean\n")
    done = guard(repo, "ci-terms", "--base", base, "--head", "HEAD", "--lists", str(lists), "--plain")
    assert done.returncode == 0 and "0 match(es)" in done.stdout


def test_ci_terms_without_the_key_fails_and_says_why(repo, tmp_path):
    lists = tmp_path / "lists"
    lists.mkdir()
    (lists / "someone.age").write_text("-----BEGIN AGE ENCRYPTED FILE-----\n")
    done = guard(repo, "ci-terms", "--head", "HEAD", "--lists", str(lists))
    assert done.returncode == 1 and "needs a maintainer-approved run" in done.stderr


def test_ci_terms_with_no_lists_has_nothing_to_check(repo, tmp_path):
    (tmp_path / "lists").mkdir()
    done = guard(repo, "ci-terms", "--head", "HEAD", "--lists", str(tmp_path / "lists"))
    assert done.returncode == 0 and "nothing to check" in done.stdout


def test_tripwire_reports_commit_path_and_list_only(repo, tmp_path):
    lists = tmp_path / "lists"
    lists.mkdir()
    (lists / "a.txt").write_text(TERMS)
    c = commit(repo, "old.md", "Sam Okafor was here\n", "history")
    commit(repo, "old.md", "gone now\n", "removed")
    done = guard(repo, "tripwire", "--lists", str(lists), "--plain", "--markdown")
    assert done.returncode == 1 and c[:12] in done.stdout and "`old.md`" in done.stdout and "list 1" in done.stdout
    assert_quiet(done.stdout + done.stderr)


def test_encrypt_terms_round_trip(repo, tmp_path):
    if not (shutil.which("age") and shutil.which("age-keygen")):
        pytest.skip("age is not installed")
    key = tmp_path / "key.txt"
    sh(tmp_path, "age-keygen", "-o", str(key))
    public = next(ln.split(": ", 1)[1] for ln in key.read_text().splitlines() if "public key" in ln)
    recipient = tmp_path / "recipient.txt"
    recipient.write_text(f"# the repo key\n{public}\n")
    terms = tmp_path / "terms.txt"
    terms.write_text(TERMS)
    lists = tmp_path / "lists"
    done = guard(repo, "encrypt-terms", "--terms", str(terms), "--recipients", str(recipient),
                 "--out", str(lists / "someone.age"))
    assert done.returncode == 0, done.stderr
    assert "okafor" not in (lists / "someone.age").read_text().lower()
    base = head(repo)
    commit(repo, "n.md", "ask Sam Okafor\n")
    import os
    env = {**os.environ, "GUARD_AGE_KEY": key.read_text()}
    done = guard(repo, "ci-terms", "--base", base, "--head", "HEAD", "--lists", str(lists), env=env)
    assert done.returncode == 1 and "n.md:1" in done.stdout
    assert_quiet(done.stdout + done.stderr)


def test_encrypt_terms_refuses_the_placeholder_recipient(repo, tmp_path):
    terms = tmp_path / "terms.txt"
    terms.write_text(TERMS)
    if not shutil.which("age"):
        pytest.skip("age is not installed")
    done = guard(repo, "encrypt-terms", "--terms", str(terms), "--recipients", str(ROOT / "guard/recipient.txt"),
                 "--out", str(tmp_path / "x.age"))
    assert done.returncode == 1 and "no age recipient" in done.stderr


# --- data shape ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path,size,content,bad", [
    ("export/memories.jsonl", 10, b"{}", True),
    ("tests/fixtures/search.jsonl", 10, b"{}", False),
    ("backup/db.dump", 10, b"", True),
    ("x/db.sql.gz", 10, b"", True),
    ("memory-export/core.md", 10, b"", True),
    (".env", 10, b"", True),
    ("config/secrets.env", 10, b"", True),
    ("settings.env", 10, b"", True),
    ("examples/overlay/settings.env", 10, b"", False),
    (".env.example", 10, b"", False),
    ("src/big.py", 2 * 1024 * 1024, None, True),
    ("docs/diagrams/poster.pdf", 2 * 1024 * 1024, None, False),
    ("docs/diagrams/huge.pdf", 6 * 1024 * 1024, None, True),
    ("notes.md", 900, b"id 123e4567-e89b-12d3-a456-426614174000\n" * 20, True),
    ("notes.md", 900, b"id 123e4567-e89b-12d3-a456-426614174000\n" * 3, False),
    ("tests/fixtures/ids.json", 900, b"123e4567-e89b-12d3-a456-426614174000 " * 30, False),
    ("src/canopy/api.py", 100, b"print('hi')", False),
])
def test_data_shape_rules(path, size, content, bad):
    assert bool(g.shape_rules(path, size, content)) is bad


def test_data_shape_checks_every_commit_of_the_range(repo):
    base = head(repo)
    commit(repo, "out/memories.jsonl", "{}\n")
    sh(repo, "git", "rm", "-q", "out/memories.jsonl")
    sh(repo, "git", "commit", "-q", "-m", "gone again")
    done = guard(repo, "data-shape", "--base", base, "--head", "HEAD")
    assert done.returncode == 1 and "out/memories.jsonl" in done.stdout
    assert guard(repo, "data-shape", "--tree").returncode == 0


def test_this_repo_passes_data_shape():
    assert guard(ROOT, "data-shape", "--tree").returncode == 0


# --- read-only checkouts and maintainer mode -------------------------------------------------------------------

@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A clone of a bare origin, with the shipped guard in it, as clients/canopy's REPO."""
    origin = tmp_path / "origin.git"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    r = tmp_path / "canopy"
    sh(tmp_path, "git", "clone", "-q", str(origin), str(r))
    shutil.copytree(ROOT / "guard", r / "guard")
    commit(r, "README.md", "hello\n", "first")
    sh(r, "git", "push", "-q", "origin", "main")
    sh(r, "git", "config", "core.hooksPath", str(tmp_path / "own-hooks"))
    sh(r, "git", "config", "credential.helper", "store")
    agent = tmp_path / "agent"
    agent.mkdir()
    monkeypatch.setenv("CANOPY_AGENT_DATA", str(agent))
    monkeypatch.setenv("CANOPY_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(cli, "REPO", r)
    monkeypatch.setattr(cli, "IN_CLI", False)
    cli.NOTICES.clear()
    return r


def cfg(r, key):
    done = sh(r, "git", "config", "--local", "--get", key, check=False)
    return done.stdout.rstrip("\n") if done.returncode == 0 else None


def test_a_user_install_cannot_push(checkout, capsys):
    assert cli.mark_user_install() is True
    assert cfg(checkout, "remote.origin.pushurl") == cli.READONLY_PUSHURL
    assert cfg(checkout, "credential.helper") == ""
    assert cfg(checkout, "core.hooksPath").endswith("canopy-readonly-hooks")
    assert cfg(checkout, "canopy.savedHooksPath").endswith("own-hooks")
    assert cfg(checkout, "canopy.savedCredentialHelper") == "store"
    assert "user install" in capsys.readouterr().err
    assert cli.mark_user_install() is False   # nothing left to change, and no second note
    assert capsys.readouterr().err == ""
    commit(checkout, "a.md", "clean\n")
    done = sh(checkout, "git", "push", "origin", "main", check=False)
    assert done.returncode != 0
    assert "user install" in done.stderr or "DISABLED" in done.stderr


def test_maintainer_on_needs_a_terms_file(checkout):
    cli.mark_user_install()
    with pytest.raises(SystemExit, match="needs your terms file"):
        cli.maintainer(["on"])
    assert cfg(checkout, "remote.origin.pushurl") == cli.READONLY_PUSHURL


def test_maintainer_on_pushes_through_the_guard_and_off_locks_again(checkout, tmp_path):
    cli.mark_user_install()
    terms = tmp_path / "agent" / "guard" / "terms.txt"
    terms.parent.mkdir()
    terms.write_text(TERMS)
    assert cli.maintainer(["on"]) == 0
    assert cfg(checkout, "remote.origin.pushurl") is None
    assert cfg(checkout, "credential.helper") == "store"
    assert cfg(checkout, "core.hooksPath") == str(checkout / "guard" / "hooks")
    assert cfg(checkout, "canopy.chainHooksPath").endswith("own-hooks")
    assert cfg(checkout, "canopy.maintainer") == "true"
    assert cli.mark_user_install() is False   # maintainer mode is left alone
    commit(checkout, "a.md", "clean\n")
    assert sh(checkout, "git", "push", "-q", "origin", "main", check=False).returncode == 0
    (checkout / "b.md").write_text("see Kestrel Locks\n")
    sh(checkout, "git", "add", "b.md")
    done = sh(checkout, "git", "commit", "-q", "-m", "b", check=False)
    assert done.returncode != 0 and "b.md:1" in done.stderr   # the pre-commit hook
    (tmp_path / "no-hooks").mkdir()   # a commit made where the hooks did not run
    sh(checkout, "git", "-c", f"core.hooksPath={tmp_path / 'no-hooks'}", "commit", "-q", "-m", "b")
    done = sh(checkout, "git", "push", "-q", "origin", "main", check=False)
    assert done.returncode != 0 and "b.md:1" in done.stderr
    sh(checkout, "git", "reset", "-q", "--hard", "HEAD~1")
    assert cli.maintainer(["off"]) == 0
    assert cfg(checkout, "remote.origin.pushurl") == cli.READONLY_PUSHURL
    assert cfg(checkout, "canopy.maintainer") is None


def test_status_reports_the_mode(checkout, capsys):
    cli.mark_user_install()
    capsys.readouterr()
    cli.maintainer(["status"])
    assert "user install (read-only)" in capsys.readouterr().out

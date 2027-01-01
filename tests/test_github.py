"""Nothing here reaches GitHub: the API is faked, and Git fetches from this computer."""

import base64
import logging
import os
import shutil
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from test_source import git

from localmason import source
from localmason.server import github as github_module
from localmason.server.github import GitHub
from localmason.source import Entry, SourceError, tree_id

TOKEN = "test-token-not-real"
BASIC = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
SECRETS = [TOKEN, BASIC, base64.b64encode(TOKEN.encode()).decode()]
SHA = "0123456789abcdef0123456789abcdef01234567"

# In the order Git lists them. The attributes would change what an archive or checkout gives.
FILES = [
    Entry(".gitattributes", "100644", b"*.txt eol=crlf\nhidden.txt export-ignore\n"),
    Entry("bin/run.sh", "100755", b"#!/bin/sh\n"),
    Entry("data", "100644", bytes(range(256))),
    Entry("empty", "100644", b""),
    Entry("hidden.txt", "100644", b"one\ntwo\n"),
    Entry("link", "120000", b"hidden.txt"),
    Entry("n\u00e4me \u65e5/mixed.txt", "100644", b"one\r\ntwo\n"),
]


def commit_files(repo, entries, message="files"):
    for entry in entries:
        blob = git(repo, "hash-object", "-w", "--stdin", stdin=entry.data)
        git(repo, "update-index", "--add", "--cacheinfo", f"{entry.mode},{blob},{entry.path}")
    git(repo, "commit", "--quiet", "-m", message)
    return git(repo, "rev-parse", "HEAD")


class Remote:
    """A repository standing for owner/name on GitHub."""

    def __init__(self, root):
        self.web = root.as_uri()
        self.path = root / "owner" / "name.git"
        self.path.mkdir(parents=True)
        git(self.path, "init", "--quiet", "--initial-branch=main")
        git(self.path, "config", "user.name", "Test")
        git(self.path, "config", "user.email", "test@example.invalid")

    def client(self, **settings):
        github = GitHub(TOKEN, web=self.web, **settings)
        github._protocol = "file"
        return github


@pytest.fixture
def remote(tmp_path):
    return Remote(tmp_path / "remote")


@pytest.fixture
def commit(remote):
    return commit_files(remote.path, FILES)


@pytest.fixture
def scratch(tmp_path):
    return tmp_path / "scratch"


@pytest.fixture
def processes(monkeypatch):
    """Every process started from here on."""
    started = []

    class Recorded(subprocess.Popen):
        def __init__(self, args, **kwargs):
            super().__init__(args, **kwargs)
            started.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    return started


def assert_cleaned_up(scratch, processes):
    assert processes, "no Git process was seen"
    assert all(process.returncode is not None for process in processes)
    assert not scratch.exists() or list(scratch.iterdir()) == []


def assert_no_secret(error, processes=()):
    """Also in the chained exceptions, which a logged traceback would show."""
    seen = [str(process.args) for process in processes]
    while error is not None:
        seen += [str(error), repr(error)]
        error = error.__cause__ or error.__context__
    for secret in SECRETS:
        assert not any(secret in text for text in seen)


# resolve


def api(handler, token=TOKEN):
    github = GitHub(token)
    github._transport = httpx.MockTransport(handler)
    return github


@pytest.mark.parametrize("ref", ["main", "v1", "v1-annotated", "short"])
def test_resolve_gives_the_full_commit_id(remote, commit, ref):
    git(remote.path, "tag", "v1")
    git(remote.path, "tag", "-a", "v1-annotated", "-m", "release")
    if ref == "short":
        ref = commit[:7]

    def answer(request):
        asked = request.url.path.removeprefix("/repos/owner/name/commits/")
        sha = git(remote.path, "rev-parse", f"{asked}^{{commit}}")
        return httpx.Response(200, json={"sha": sha})

    resolved = api(answer).resolve("owner/name", ref)
    assert resolved == commit
    assert len(resolved) == 40


def test_resolve_request(monkeypatch):
    requests = []

    def answer(request):
        requests.append(request)
        return httpx.Response(200, json={"sha": SHA})

    api(answer).resolve("Some-Owner/na.me_1", "feature/a?b#c%d")
    (request,) = requests
    assert request.method == "GET"
    assert request.url.host == "api.github.com"
    assert request.url.raw_path == (b"/repos/Some-Owner/na.me_1/commits/feature%2Fa%3Fb%23c%25d")
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert set(request.extensions["timeout"].values()) == {30}


@pytest.mark.parametrize("token", [None, "", "  "])
def test_resolve_without_a_token_sends_none(token):
    def answer(request):
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"sha": SHA})

    assert api(answer, token).resolve("owner/name", "main") == SHA


BAD_REPOS = [
    "",
    "name",
    "owner/",
    "/name",
    "owner/name/more",
    "owner/..",
    "owner/.",
    "../name",
    "ow ner/name",
    "owner/na?me",
    "owner/name\n",
    "https://github.com/owner/name",
]


def never(request):
    pytest.fail(f"asked for {request.url}")


@pytest.mark.parametrize("repo", BAD_REPOS)
def test_bad_repository_names_are_refused_before_any_request(repo, scratch):
    with pytest.raises(SourceError, match="owner/name"):
        api(never).resolve(repo, "main")
    with pytest.raises(SourceError, match="owner/name"):
        list(api(never).entries(repo, SHA, scratch))
    assert not scratch.exists()


@pytest.mark.parametrize(
    "ref",
    ["", "a" * 256, "-x", ".", "a..b", "a b", "a\tb", "a\nb", "a\0b", "a\x7fb", "a\x85b",
     "a\u00a0b", "a\ud800b", "a~1", "a^", "a:b", "a\\b"],
)  # fmt: skip
def test_bad_refs_are_refused_before_any_request(ref):
    with pytest.raises(SourceError, match="ref"):
        api(never).resolve("owner/name", ref)


def test_a_ref_of_255_characters_is_accepted():
    answer = api(lambda request: httpx.Response(200, json={"sha": SHA}))
    assert answer.resolve("owner/name", "a" * 255) == SHA


@pytest.mark.parametrize(
    "body",
    [
        b"not JSON",
        b"[]",
        b"{}",
        b'{"sha": 5}',
        b'{"sha": "abc123"}',
        b'{"sha": "%s0"}' % SHA.encode(),
    ],
)
def test_resolve_needs_a_40_character_id_in_the_reply(body):
    with pytest.raises(SourceError, match="commit ID"):
        api(lambda request: httpx.Response(200, content=body)).resolve("owner/name", "main")


NOT_FOUND = "push it first, or use --files"


@pytest.mark.parametrize(
    "status, headers, body, message",
    [
        (404, {}, "Not Found", NOT_FOUND),
        (404, {}, "Not Found", "private repository the token cannot see"),
        (422, {}, "No commit found for SHA: x", NOT_FOUND),
        (409, {}, "Git Repository is empty.", NOT_FOUND),
        (401, {}, "Bad credentials", "refused the token"),
        (403, {}, "Resource not accessible", "refused the token"),
        (403, {"x-ratelimit-remaining": "0"}, "", "rate limit"),
        (403, {"retry-after": "60"}, "", "rate limit"),
        (403, {}, "You have exceeded a secondary rate limit", "rate limit"),
        (429, {}, "", "rate limit"),
        (500, {}, "", "could not be reached.*500"),
        (503, {}, "", "could not be reached.*503"),
        (301, {"location": "https://elsewhere.invalid/x"}, "", "301"),
    ],
)
def test_resolve_failures_have_plain_messages(status, headers, body, message):
    asked = []

    def answer(request):
        asked.append(request.url.host)
        return httpx.Response(status, headers=headers, json={"message": body})

    with pytest.raises(SourceError, match=message) as raised:
        api(answer).resolve("owner/name", "main")
    assert asked == ["api.github.com"]  # no redirect was followed
    assert_no_secret(raised.value)


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
def test_resolve_reports_an_unreachable_github(failure):
    def answer(request):
        raise failure(f"broke while sending {request.headers['authorization']}")

    with pytest.raises(SourceError, match="could not be reached") as raised:
        api(answer).resolve("owner/name", "main")
    assert_no_secret(raised.value)


def test_a_token_no_header_can_carry_is_refused_without_showing_it():
    with pytest.raises(ValueError, match="GitHub token") as raised:
        GitHub(f"{TOKEN}\nx")
    assert_no_secret(raised.value)


def test_repr_does_not_show_the_token():
    text = repr(GitHub(TOKEN))
    assert not any(secret in text for secret in SECRETS)


# tree_of


def test_tree_of_gives_the_tree_of_the_same_answer(remote, commit):
    tree = git(remote.path, "rev-parse", f"{commit}^{{tree}}")
    requests = []

    def answer(request):
        requests.append(request)
        body = {"sha": commit, "commit": {"tree": {"sha": tree.upper()}}}
        return httpx.Response(200, json=body)

    assert api(answer).tree_of("owner/name", "feature/a") == tree == tree_id(FILES)
    (request,) = requests
    assert request.url.raw_path == b"/repos/owner/name/commits/feature%2Fa"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    "body",
    [
        b"not JSON",
        b"[]",
        b"{}",
        b'{"commit": null}',
        b'{"commit": []}',
        b'{"commit": {"tree": "x"}}',
        b'{"commit": {"tree": {"sha": 5}}}',
        b'{"commit": {"tree": {"sha": "abc123"}}}',
        b'{"sha": "%s"}' % SHA.encode(),
    ],
)
def test_tree_of_needs_a_40_character_id_in_the_reply(body):
    with pytest.raises(SourceError, match="tree ID"):
        api(lambda request: httpx.Response(200, content=body)).tree_of("owner/name", "main")


def test_tree_of_refuses_as_resolve_does():
    with pytest.raises(SourceError, match="owner/name"):
        api(never).tree_of("owner", "main")
    with pytest.raises(SourceError, match="ref"):
        api(never).tree_of("owner/name", "a..b")
    answer = api(lambda request: httpx.Response(404, json={"message": "Not Found"}))
    with pytest.raises(SourceError, match=NOT_FOUND) as raised:
        answer.tree_of("owner/name", "main")
    assert_no_secret(raised.value)


# entries


def test_entries_are_the_raw_files_of_the_commit(remote, commit, scratch, processes):
    entries = list(remote.client().entries("owner/name", commit, scratch))
    assert entries == FILES
    assert tree_id(entries) == git(remote.path, "rev-parse", f"{commit}^{{tree}}")
    assert_cleaned_up(scratch, processes)


def test_entries_of_an_older_commit(remote, commit, scratch):
    commit_files(remote.path, [Entry("later", "100644", b"later")])
    assert list(remote.client().entries("owner/name", commit, scratch)) == FILES


def test_entries_of_a_commit_without_files(remote, scratch):
    git(remote.path, "commit", "--quiet", "--allow-empty", "-m", "nothing")
    empty = git(remote.path, "rev-parse", "HEAD")
    assert list(remote.client().entries("owner/name", empty, scratch)) == []


@pytest.mark.parametrize("commit_id", ["main", SHA[:7], f"{SHA}0", "-" * 40, f"{SHA}\n"])
def test_entries_needs_a_full_commit_id(remote, scratch, commit_id):
    with pytest.raises(SourceError, match="40"):
        list(remote.client().entries("owner/name", commit_id, scratch))
    assert not scratch.exists()


def test_entries_keeps_what_else_is_in_the_scratch_folder(remote, commit, scratch):
    scratch.mkdir()
    (scratch / "other").write_bytes(b"not ours")
    list(remote.client().entries("owner/name", commit, scratch))
    assert [path.name for path in scratch.iterdir()] == ["other"]


def test_the_token_is_in_no_argument_list(remote, commit, scratch, processes):
    list(remote.client().entries("owner/name", commit, scratch))
    assert any("fetch" in process.args for process in processes)
    for secret in SECRETS:
        assert not any(secret in str(process.args) for process in processes)


def test_a_missing_commit_is_not_found(remote, commit, scratch, processes):
    with pytest.raises(SourceError, match=NOT_FOUND) as raised:
        list(remote.client().entries("owner/name", SHA, scratch))
    assert_no_secret(raised.value, processes)
    assert_cleaned_up(scratch, processes)


def test_a_submodule_is_refused_before_any_file(remote, commit, scratch, processes):
    git(remote.path, "update-index", "--add", "--cacheinfo", f"160000,{commit},vendor/sub")
    git(remote.path, "commit", "--quiet", "-m", "submodule")
    with_submodule = git(remote.path, "rev-parse", "HEAD")
    with pytest.raises(SourceError, match="vendor/sub.*submodule"):
        next(remote.client().entries("owner/name", with_submodule, scratch))
    assert_cleaned_up(scratch, processes)


def test_a_file_over_the_limit_is_refused(remote, commit, scratch, processes):
    assert list(remote.client(max_file=256).entries("owner/name", commit, scratch)) == FILES
    entries = remote.client(max_file=255).entries("owner/name", commit, scratch)
    with pytest.raises(SourceError, match="data.*larger than 255"):
        list(entries)
    assert_cleaned_up(scratch, processes)


def test_the_default_file_limit_is_that_of_a_source():
    assert GitHub(None)._max_file == source.MAX_FILE
    assert GitHub(None)._max_unpacked == 2 * 1024**3


def test_the_total_is_limited(remote, commit, scratch, processes):
    total = sum(len(entry.data) for entry in FILES)
    client = remote.client(max_unpacked=total)
    assert list(client.entries("owner/name", commit, scratch)) == FILES
    entries = remote.client(max_unpacked=total - 1).entries("owner/name", commit, scratch)
    got = []
    with pytest.raises(SourceError, match=f"more than {total - 1} bytes"):
        for entry in entries:
            got.append(entry)
    assert got == FILES[:-1]
    assert_cleaned_up(scratch, processes)


def test_the_number_of_files_is_limited(remote, commit, scratch, processes, monkeypatch):
    monkeypatch.setattr(source, "MAX_ENTRIES", len(FILES) - 1)
    with pytest.raises(SourceError, match="more than 6 files"):
        next(remote.client().entries("owner/name", commit, scratch))
    assert_cleaned_up(scratch, processes)


def test_closing_early_cleans_up(remote, scratch, processes):
    # More than a pipe holds, so that Git is still writing when the reader stops.
    big = commit_files(remote.path, [Entry(name, "100644", b"x" * 300_000) for name in "abc"])
    entries = remote.client().entries("owner/name", big, scratch)
    assert next(entries).path == "a"
    assert any(process.poll() is None for process in processes)
    entries.close()
    assert_cleaned_up(scratch, processes)


def test_many_files_do_not_deadlock(remote, scratch):
    # More requests and answers than the pipes to and from Git hold.
    files = [Entry(f"{n:04}", "100644", b"y" * 100) for n in range(2000)]
    blob = git(remote.path, "hash-object", "-w", "--stdin", stdin=b"y" * 100)
    listing = "".join(f"100644 {blob}\t{entry.path}\n" for entry in files)
    git(remote.path, "update-index", "--index-info", stdin=listing.encode())
    git(remote.path, "commit", "--quiet", "-m", "many")
    many = git(remote.path, "rev-parse", "HEAD")
    assert list(remote.client().entries("owner/name", many, scratch)) == files


def test_only_https_is_allowed(remote, commit, scratch, processes):
    github = GitHub(TOKEN, web=remote.web)
    with pytest.raises(SourceError, match="not allowed"):
        list(github.entries("owner/name", commit, scratch))
    assert_cleaned_up(scratch, processes)


def test_git_ignores_the_callers_settings(remote, commit, scratch, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    rewrite = f'[url "file:///nowhere/"]\n\tinsteadOf = {remote.web}/\n'
    (home / ".gitconfig").write_text(rewrite, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(tmp_path / "objects"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'url.file:///nowhere/.insteadOf={remote.web}/'")
    assert list(remote.client().entries("owner/name", commit, scratch)) == FILES
    assert not (tmp_path / "elsewhere").exists()
    assert not (tmp_path / "objects").exists()


def test_git_environment(monkeypatch):
    monkeypatch.setenv("GIT_TRACE", "1")
    monkeypatch.setenv("SSH_ASKPASS", "ask")
    env = GitHub(TOKEN)._environment(authorize=True)
    assert "GIT_TRACE" not in env and "SSH_ASKPASS" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    pairs = {
        env[f"GIT_CONFIG_KEY_{n}"]: env[f"GIT_CONFIG_VALUE_{n}"]
        for n in range(int(env["GIT_CONFIG_COUNT"]))
    }
    assert pairs["credential.helper"] == ""
    assert pairs["core.hooksPath"]
    assert pairs["http.https://github.com/.extraHeader"] == f"Authorization: Basic {BASIC}"
    local = GitHub(TOKEN)._environment(authorize=False)
    assert not any(secret in value for value in local.values() for secret in SECRETS)


# entries over HTTP, from a server on this computer


@pytest.fixture
def serve(monkeypatch):
    """Start a web server that answers every GET with the given function."""
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    servers = []

    def start(answer):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                answer(self)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def http_client(web, token=TOKEN):
    github = GitHub(token, web=web)
    github._protocol = "http"
    return github


def reply(handler, status, headers=(), body=b""):
    handler.send_response(status)
    for name, value in headers:
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


@pytest.mark.parametrize(
    "status, message",
    [
        (401, "refused the token"),
        (403, "refused the token"),
        (404, NOT_FOUND),
        (429, "rate limit"),
        (502, "could not be reached"),
    ],
)
def test_fetch_failures_have_plain_messages(serve, scratch, processes, status, message):
    sent = []

    def answer(handler):
        sent.append(handler.headers["Authorization"])
        # Git shows a plain-text body, so this is a server that echoes what it was sent.
        echo = f"you sent {handler.headers['Authorization']} and {' and '.join(SECRETS)}"
        reply(handler, status, [("Content-Type", "text/plain")], echo.encode())

    with pytest.raises(SourceError, match=message) as raised:
        list(http_client(serve(answer)).entries("owner/name", SHA, scratch))
    assert sent[0] == f"Basic {BASIC}"
    if status != 401:  # for which Git shows nothing of the server's answer
        assert "you sent Basic ***" in str(raised.value)
    assert_no_secret(raised.value, processes)
    assert_cleaned_up(scratch, processes)


def test_fetch_follows_no_redirect(serve, scratch):
    elsewhere = []

    def other(handler):
        elsewhere.append(handler.headers["Authorization"])
        reply(handler, 404)

    there = serve(other)
    here = serve(lambda handler: reply(handler, 302, [("Location", there + handler.path)]))
    with pytest.raises(SourceError, match="302"):
        list(http_client(here).entries("owner/name", SHA, scratch))
    assert elsewhere == []


def test_fetch_of_an_unreachable_server(scratch):
    with ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as closed:
        port = closed.server_port
    with pytest.raises(SourceError, match="could not be reached"):
        list(http_client(f"http://127.0.0.1:{port}").entries("owner/name", SHA, scratch))


def test_a_slow_fetch_is_stopped_with_all_its_processes(serve, scratch, processes):
    hung_up = threading.Event()

    def answer(handler):
        handler.connection.settimeout(30)
        try:
            handler.connection.recv(1)  # returns when Git's end of the connection goes away
        except ConnectionError:
            pass
        except TimeoutError:
            return
        hung_up.set()

    github = http_client(serve(answer))
    assert github._fetch_timeout == 600
    github._fetch_timeout = 3
    with pytest.raises(SourceError, match="did not finish within the time limit of 3 seconds"):
        list(github.entries("owner/name", SHA, scratch))
    # The connection belongs to a child of the git that was started.
    assert hung_up.wait(10)
    assert_cleaned_up(scratch, processes)


def test_a_fetch_can_be_stopped(serve, scratch, processes):
    fetching, hung_up = threading.Event(), threading.Event()

    def answer(handler):
        fetching.set()
        handler.connection.settimeout(30)
        try:
            handler.connection.recv(1)
        except ConnectionError:
            pass
        except TimeoutError:
            return
        hung_up.set()

    entries = http_client(serve(answer)).entries("owner/name", SHA, scratch, fetching.is_set)
    with pytest.raises(SourceError, match="was stopped"):
        list(entries)
    assert hung_up.wait(10)
    assert_cleaned_up(scratch, processes)


# Git's error text


class Failed:
    """A Git that has ended with an error."""

    def wait(self, timeout=None):
        return 128


def git_error(tmp_path, said, token=TOKEN):
    """The message made of this error log."""
    work = tmp_path / "scratch" / "fetch-abc"
    work.mkdir(parents=True)
    (work / "git.log").write_bytes(said.encode())
    with pytest.raises(SourceError) as raised:
        GitHub(token)._finish(Failed(), work / "git.log", "owner/name")
    return str(raised.value)


@pytest.mark.parametrize(
    "secret", [TOKEN, BASIC, f"Authorization: Basic {BASIC}"], ids=["token", "base64", "header"]
)
def test_a_secret_across_the_cut_is_removed_whole(tmp_path, secret):
    # The last 2000 characters of the log, as written, begin with the secret's last 12. Few
    # enough that no shorter form of the token is left whole to be found.
    said = "x " * 100 + secret + "z" * (2000 - 12)
    message = git_error(tmp_path, said)
    assert secret[-8:] not in message
    assert "***" in message


def test_a_secret_across_the_start_of_what_is_read_is_dropped(tmp_path):
    # Long, so that what is left once they are hidden reaches back to where reading began.
    token = "t" + "q" * 199
    said = token * 400
    assert (len(said) - github_module.LOG_WINDOW) % len(token), "the start must split a token"
    detail = git_error(tmp_path, said, token).split("\n", 1)[1]
    assert detail and set(detail) == {"*"}


def test_only_the_end_of_a_long_error_is_shown(tmp_path):
    message = git_error(tmp_path, "start " + "filler " * 20_000 + "the end")
    assert message.endswith("the end")
    assert "start" not in message
    assert len(message.split("\n", 1)[1]) <= 2000


def test_control_characters_are_removed_and_lines_joined(tmp_path):
    said = "one\r\ntwo\nthree\rfour\tfive \x1b[31mred\x00\x07\x7f\x9b \u202eback\n"
    detail = git_error(tmp_path, said).split("\n", 1)[1]
    assert detail == "one two three four five [31mred back"


def test_a_token_split_by_control_characters_is_not_put_together(tmp_path):
    message = git_error(tmp_path, f"{TOKEN[:5]}\x00{TOKEN[5:]}")
    assert TOKEN not in message
    assert "***" in message


def test_the_servers_own_paths_are_replaced(tmp_path):
    scratch = tmp_path / "scratch"
    work = scratch / "fetch-abc"
    said = f"a {work}{os.sep}repo b {work.as_posix()}/repo c {scratch} d {scratch.as_posix()}/x"
    message = git_error(tmp_path, said)
    assert str(tmp_path) not in message and tmp_path.as_posix() not in message
    assert "a <scratch>" in message and "c <scratch> d <scratch>/x" in message


# removing the scratch folder


def failing_rmtree(monkeypatch, function, path):
    """Make every removal report this one failure to its handler, as rmtree would."""

    def rmtree(folder, onexc):
        onexc(function, str(path), PermissionError("denied"))

    monkeypatch.setattr(shutil, "rmtree", rmtree)


def test_making_a_file_writable_keeps_its_other_permissions(tmp_path, monkeypatch):
    path = tmp_path / "object"
    path.write_bytes(b"")
    path.chmod(0o444)
    modes = []
    chmod = os.chmod

    def recording_chmod(target, mode):
        modes.append(mode)
        chmod(target, mode)

    monkeypatch.setattr(os, "chmod", recording_chmod)
    failing_rmtree(monkeypatch, os.unlink, path)
    github_module._remove(tmp_path)
    assert stat.S_IMODE(modes[0]) == 0o644
    assert not path.exists()


def test_a_folder_that_cannot_be_opened_is_logged_not_raised(tmp_path, monkeypatch, caplog):
    failing_rmtree(monkeypatch, os.open, tmp_path)
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: None)
    github_module._remove(tmp_path)
    assert "could not remove" in caplog.text and "denied" in caplog.text


@pytest.mark.parametrize("found", [True, False], ids=["success", "failure"])
def test_a_failed_cleanup_hides_nothing(remote, commit, scratch, monkeypatch, caplog, found):
    def rmtree(folder, onexc):
        raise OSError("the disk is unwell")

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: None)
    entries = remote.client().entries("owner/name", commit if found else SHA, scratch)
    with caplog.at_level(logging.WARNING):
        if found:
            assert list(entries) == FILES
        else:
            with pytest.raises(SourceError, match=NOT_FOUND):
                list(entries)
    assert "the disk is unwell" in caplog.text
    assert not any(secret in caplog.text for secret in SECRETS)

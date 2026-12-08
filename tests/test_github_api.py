"""GitHub API tests.

These use a real ``requests.Session`` with a fake transport adapter mounted, so header,
auth hook, redirect and .netrc behaviour are exercised for real; only the network is fake.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

from conftest import FAKE_TOKEN
from declaude import github_api
from declaude.auth import REDACTED, REDACTOR
from declaude.github_api import (
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    NotFoundError,
    RateLimitError,
    parse_repo,
    validate_clone_url,
    validate_login,
    validate_repo_name,
)

LOGIN = "octo"
Reply = tuple[int, object, dict[str, str]]


class FakeAdapter(BaseAdapter):
    def __init__(self, handler: Callable[[requests.PreparedRequest], Reply]):
        super().__init__()
        self.handler = handler
        self.requests: list[requests.PreparedRequest] = []
        self.send_kwargs: list[dict] = []

    def send(self, request, **kwargs):
        self.requests.append(request)
        self.send_kwargs.append(kwargs)
        outcome = self.handler(request)
        if isinstance(outcome, Exception):
            raise outcome
        status, body, headers = outcome
        response = requests.Response()
        response.status_code = status
        response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
        response.headers = CaseInsensitiveDict(headers)
        response.url = request.url
        response.request = request
        response.reason = "reason"
        return response

    def close(self):
        pass


def make_client(handler) -> tuple[GitHubClient, FakeAdapter]:
    adapter = FakeAdapter(handler)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return GitHubClient(FAKE_TOKEN, session=session), adapter


def repo_json(name: str, owner: str = LOGIN, **overrides) -> dict:
    data = {
        "name": name,
        "owner": {"login": owner},
        "clone_url": f"https://github.com/{owner}/{name}.git",
        "private": False,
        "fork": False,
        "archived": False,
        "default_branch": "main",
        "size": 12,
    }
    data.update(overrides)
    return data


def ok(body, headers=None) -> Reply:
    return 200, body, headers or {}


# --- validation ----------------------------------------------------------------------


@pytest.mark.parametrize("name", ["my-app", "a.b_c", "x", "x" * 100, "dotfiles.", "..a"])
def test_valid_repo_names(name):
    assert validate_repo_name(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "-rf", "--upload-pack=x", ".", "..", "a/b", "../x", "a b", "a\nb", "x" * 101, "ré", None],
)
def test_invalid_repo_names(name):
    with pytest.raises(GitHubError, match="Invalid repository name"):
        validate_repo_name(name)


@pytest.mark.parametrize("login", ["octo", "a", "a-b-c", "A1", "x" * 39])
def test_valid_logins(login):
    assert validate_login(login) == login


@pytest.mark.parametrize("login", ["", "-octo", "octo-", "a--b", "a_b", "x" * 40, None, 7])
def test_invalid_logins(login):
    with pytest.raises(GitHubError):
        validate_login(login)


def test_valid_clone_url():
    url = "https://github.com/octo/app.git"
    assert validate_clone_url(url, "octo", "app") == url


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/octo/app.git",
        "https://github.com.evil.example/octo/app.git",
        "https://token@github.com/octo/app.git",
        "git@github.com:octo/app.git",
        "https://github.com/octo/app.git\n",
        "https://github.com/octo/app.git --upload-pack=x",
        "https://github.com/other/app.git",
        "https://github.com/octo/other.git",
        "https://GITHUB.com/octo/app.git",
        "--upload-pack=touch /tmp/x",
        None,
    ],
)
def test_invalid_clone_urls(url):
    with pytest.raises(GitHubError, match="Unexpected clone URL"):
        validate_clone_url(url, "octo", "app")


def test_parse_repo_rejects_other_owner():
    with pytest.raises(GitHubError, match="not owned by"):
        parse_repo(repo_json("app", owner="someone-else"), LOGIN)


def test_parse_repo_owner_match_is_case_insensitive():
    repo = parse_repo(repo_json("app", owner="Octo"), "octo")
    assert repo.full_name == "Octo/app"


# --- requests behaviour --------------------------------------------------------------


def test_token_timeouts_and_tls_on_every_request():
    client, adapter = make_client(lambda r: ok({"login": LOGIN}))
    client.check_token()
    request = adapter.requests[0]
    assert request.headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
    assert request.headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert adapter.send_kwargs[0]["timeout"] == (10, 30)
    assert adapter.send_kwargs[0]["verify"] is True


def test_netrc_cannot_replace_the_token(monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine api.github.com login intruder password netrc-password\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    client, adapter = make_client(lambda r: ok({"login": LOGIN}))
    client.check_token()
    assert adapter.requests[0].headers["Authorization"] == f"Bearer {FAKE_TOKEN}"


def test_redirects_are_not_followed():
    client, adapter = make_client(
        lambda r: (301, {"message": "Moved"}, {"Location": "https://evil.example/user"})
    )
    with pytest.raises(GitHubError, match="redirect"):
        client.check_token()
    assert len(adapter.requests) == 1


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/user",
        "http://api.github.com/user",
        "https://api.github.com.evil.example/user",
        "https://user:pw@api.github.com/user",
        "https://api.github.com:8443/user",
    ],
)
def test_refuses_to_send_token_outside_api_host(url):
    client, adapter = make_client(lambda r: ok({}))
    with pytest.raises(GitHubError, match="Refusing to contact"):
        client._get(url)
    assert adapter.requests == []


def test_network_error_is_wrapped_and_redacted():
    REDACTOR.add_token(FAKE_TOKEN)
    client, _ = make_client(lambda r: requests.ConnectionError(f"boom {FAKE_TOKEN}"))
    with pytest.raises(GitHubError) as excinfo:
        client.check_token()
    assert FAKE_TOKEN not in str(excinfo.value)
    assert REDACTED in str(excinfo.value)


def test_error_message_from_api_is_redacted():
    REDACTOR.add_token(FAKE_TOKEN)
    client, _ = make_client(lambda r: (500, {"message": f"server saw {FAKE_TOKEN}"}, {}))
    with pytest.raises(GitHubError) as excinfo:
        client.check_token()
    assert FAKE_TOKEN not in str(excinfo.value)
    assert "500" in str(excinfo.value)


# --- status codes --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "error", "text"),
    [
        ((401, {"message": "Bad credentials"}, {}), GitHubAuthError, "rejected the token"),
        (
            (403, {"message": "API rate limit exceeded"}, {"X-RateLimit-Remaining": "0"}),
            RateLimitError,
            "rate limit",
        ),
        ((429, {"message": "slow down"}, {"Retry-After": "30"}), RateLimitError, "30 second"),
        (
            (403, {"message": "Resource not accessible by integration"}, {}),
            GitHubAuthError,
            "GitHub Actions",
        ),
        ((403, {"message": "Forbidden"}, {}), GitHubAuthError, "refused access"),
        ((404, {"message": "Not Found"}, {}), NotFoundError, "Not found"),
        ((502, b"<html>bad gateway</html>", {}), GitHubError, "502"),
    ],
)
def test_error_statuses(reply, error, text):
    client, _ = make_client(lambda r: reply)
    with pytest.raises(error, match=text):
        client.check_token()


def test_invalid_json():
    client, _ = make_client(lambda r: ok(b"not json"))
    with pytest.raises(GitHubError, match="valid JSON"):
        client.check_token()


# --- check_token ---------------------------------------------------------------------


def test_fine_grained_token_has_unknown_scopes():
    client, _ = make_client(lambda r: ok({"login": LOGIN}))
    info = client.check_token()
    assert info.login == LOGIN
    assert info.scopes is None
    assert info.public_repos_only is False


def test_classic_token_with_repo_scope():
    client, _ = make_client(lambda r: ok({"login": LOGIN}, {"X-OAuth-Scopes": "repo, workflow"}))
    info = client.check_token()
    assert info.scopes == {"repo", "workflow"}
    assert info.public_repos_only is False


def test_classic_token_with_public_repo_only():
    client, _ = make_client(lambda r: ok({"login": LOGIN}, {"X-OAuth-Scopes": "public_repo"}))
    assert client.check_token().public_repos_only is True


@pytest.mark.parametrize("scopes", ["", "read:user, gist"])
def test_classic_token_without_push_scope(scopes):
    client, _ = make_client(lambda r: ok({"login": LOGIN}, {"X-OAuth-Scopes": scopes}))
    with pytest.raises(GitHubAuthError, match="'repo' scope"):
        client.check_token()


def test_check_token_rejects_bad_login():
    client, _ = make_client(lambda r: ok({"login": "--upload-pack"}))
    with pytest.raises(GitHubError):
        client.check_token()


# --- list_owned_repos ----------------------------------------------------------------


def _paged(pages: dict[int, list[dict]], next_url: Callable[[int], str] | None = None):
    def handler(request):
        query = parse_qs(urlsplit(request.url).query)
        page = int(query.get("page", ["1"])[0])
        headers = {}
        if page + 1 in pages:
            default = f"{github_api.API_ROOT}/user/repos?affiliation=owner&page={page + 1}"
            url = next_url(page + 1) if next_url else default
            headers["Link"] = f'<{url}>; rel="next"'
        return ok(pages[page], headers)

    return handler


def test_lists_all_pages_with_owner_affiliation():
    pages = {
        1: [repo_json(f"r{i}") for i in range(100)],
        2: [repo_json(f"s{i}") for i in range(100)],
        3: [repo_json("last")],
    }
    client, adapter = make_client(_paged(pages))
    listing = client.list_owned_repos(LOGIN)
    assert len(listing.repos) == 201
    assert listing.skipped == []
    assert len(adapter.requests) == 3
    first = parse_qs(urlsplit(adapter.requests[0].url).query)
    assert first["affiliation"] == ["owner"]
    assert first["per_page"] == ["100"]
    assert first["visibility"] == ["all"]


def test_skips_forks_archived_and_invalid_entries():
    page = [
        repo_json("keep"),
        repo_json("forked", fork=True),
        repo_json("old", archived=True),
        repo_json("-evil", clone_url="https://github.com/octo/-evil.git"),
        repo_json("weird", clone_url="https://evil.example/octo/weird.git"),
        repo_json("theirs", owner="someone-else"),
        "not an object",
    ]
    client, _ = make_client(lambda r: ok(page))
    listing = client.list_owned_repos(LOGIN)
    assert [r.name for r in listing.repos] == ["keep"]
    reasons = dict(listing.skipped)
    assert reasons["forked"] == "fork"
    assert reasons["old"] == "archived"
    assert reasons["-evil"].startswith("invalid")
    assert reasons["weird"].startswith("invalid")
    assert reasons["theirs"].startswith("invalid")
    assert len(listing.skipped) == 6


def test_public_only_asks_for_public_and_drops_private_anyway():
    page = [repo_json("pub"), repo_json("priv", private=True)]
    client, adapter = make_client(lambda r: ok(page))
    listing = client.list_owned_repos(LOGIN, public_only=True)
    assert parse_qs(urlsplit(adapter.requests[0].url).query)["visibility"] == ["public"]
    assert [r.name for r in listing.repos] == ["pub"]
    assert listing.skipped == [("priv", "private")]


def test_next_link_to_another_host_is_refused():
    pages = {1: [repo_json("a")], 2: [repo_json("b")]}
    client, adapter = make_client(
        _paged(pages, next_url=lambda p: f"https://evil.example/x?page={p}")
    )
    with pytest.raises(GitHubError, match="Refusing to contact"):
        client.list_owned_repos(LOGIN)
    assert all(urlsplit(r.url).hostname == "api.github.com" for r in adapter.requests)


def test_pagination_loop_is_detected():
    def handler(request):
        return ok([repo_json("a")], {"Link": f'<{request.url}>; rel="next"'})

    client, _ = make_client(handler)
    with pytest.raises(GitHubError, match="pagination loop"):
        client.list_owned_repos(LOGIN)


def test_page_cap(monkeypatch):
    monkeypatch.setattr(github_api, "MAX_PAGES", 3)
    pages = {i: [repo_json(f"r{i}")] for i in range(1, 10)}
    client, adapter = make_client(_paged(pages))
    with pytest.raises(GitHubError, match="after 3 pages"):
        client.list_owned_repos(LOGIN)
    assert len(adapter.requests) == 3


def test_non_list_page_is_an_error():
    client, _ = make_client(lambda r: ok({"message": "huh"}))
    with pytest.raises(GitHubError, match="listing repositories"):
        client.list_owned_repos(LOGIN)


# --- get_repo ------------------------------------------------------------------------


def test_get_repo():
    client, adapter = make_client(lambda r: ok(repo_json("app")))
    repo = client.get_repo(LOGIN, "app")
    assert repo.clone_url == "https://github.com/octo/app.git"
    assert urlsplit(adapter.requests[0].url).path == "/repos/octo/app"


@pytest.mark.parametrize("name", ["-x", "../secrets", "a/b"])
def test_get_repo_validates_name_before_any_request(name):
    client, adapter = make_client(lambda r: ok(repo_json("app")))
    with pytest.raises(GitHubError, match="Invalid repository name"):
        client.get_repo(LOGIN, name)
    assert adapter.requests == []


def test_get_repo_not_found():
    client, _ = make_client(lambda r: (404, {"message": "Not Found"}, {}))
    with pytest.raises(NotFoundError, match="octo/missing was not found"):
        client.get_repo(LOGIN, "missing")


@pytest.mark.parametrize(
    ("overrides", "public_only", "text"),
    [
        ({"fork": True}, False, "a fork"),
        ({"archived": True}, False, "archived"),
        ({"private": True}, True, "private"),
    ],
)
def test_get_repo_refuses_skipped_kinds(overrides, public_only, text):
    client, _ = make_client(lambda r: ok(repo_json("app", **overrides)))
    with pytest.raises(GitHubError, match=text):
        client.get_repo(LOGIN, "app", public_only=public_only)


def test_get_repo_renamed_is_reported():
    client, _ = make_client(
        lambda r: (301, {}, {"Location": "https://api.github.com/repositories/1"})
    )
    with pytest.raises(GitHubError, match="renamed"):
        client.get_repo(LOGIN, "old-name")

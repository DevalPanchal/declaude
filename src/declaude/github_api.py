"""GitHub REST API access: token check, paginated repository listing, URL validation.

Every request goes to ``https://api.github.com`` only, with TLS verification, explicit
timeouts, and redirects disabled. The token is attached by an auth hook that refuses any
other host, so a malicious pagination link or redirect can't send it elsewhere.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests
from requests.auth import AuthBase

from declaude import __version__
from declaude.auth import redact, redact_exception

API_HOST = "api.github.com"
API_ROOT = f"https://{API_HOST}"
TIMEOUT = (10, 30)  # (connect, read) seconds
PER_PAGE = 100
MAX_PAGES = 1000  # 100,000 repositories: a guard against a runaway pagination loop.

_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": f"declaude/{__version__}",
}

# GitHub logins: alphanumerics and single hyphens, no leading hyphen, at most 39 chars.
_LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")
# GitHub repository names: letters, digits, '.', '-', '_'.
_REPO_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")

ACTIONS_HELP = (
    "This looks like a GitHub Actions GITHUB_TOKEN, which can't list or push to your "
    "repositories. Use a fine-grained personal access token instead (see README)."
)


class GitHubError(RuntimeError):
    """A GitHub API call failed. The message is already redacted."""


class GitHubAuthError(GitHubError):
    """The token was rejected or lacks the access declaude needs."""


class RateLimitError(GitHubError):
    """GitHub's API rate limit was hit."""


class NotFoundError(GitHubError):
    """The requested resource doesn't exist or the token can't see it."""


# --- validation ----------------------------------------------------------------------


def validate_login(login: object) -> str:
    if not isinstance(login, str) or not _LOGIN_RE.fullmatch(login):
        raise GitHubError(f"Unexpected GitHub login from the API: {login!r}")
    return login


def validate_repo_name(name: object) -> str:
    """Accept only a bare repository name that can't be mistaken for a git option or path."""
    if (
        not isinstance(name, str)
        or not _REPO_NAME_RE.fullmatch(name)
        or name.startswith("-")
        or name in {".", ".."}
    ):
        raise GitHubError(
            f"Invalid repository name {name!r}: use only letters, digits, '.', '-' and '_', "
            "and don't start with '-'."
        )
    return name


def validate_clone_url(url: object, owner: str, name: str) -> str:
    """The clone URL must be exactly ``https://github.com/<owner>/<name>.git``."""
    expected = f"https://github.com/{owner}/{name}.git"
    if url != expected:
        raise GitHubError(f"Unexpected clone URL {url!r} for {owner}/{name}")
    return expected


def _check_api_url(url: str) -> None:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != API_HOST
        or parts.port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
    ):
        raise GitHubError(f"Refusing to contact a URL outside {API_ROOT}: {url!r}")


# --- data ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Repo:
    name: str
    owner: str
    clone_url: str
    private: bool
    fork: bool
    archived: bool
    default_branch: str | None
    size_kb: int

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class TokenInfo:
    login: str
    # None when GitHub doesn't report scopes (fine-grained PATs, app tokens). Those are
    # checked per repository when pushing instead.
    scopes: frozenset[str] | None

    @property
    def public_repos_only(self) -> bool:
        """A classic token with ``public_repo`` but not ``repo`` can't push to private repos."""
        return self.scopes is not None and "repo" not in self.scopes


@dataclass
class RepoListing:
    repos: list[Repo] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (name, reason)


def parse_repo(data: dict, login: str) -> Repo:
    """Validate one repository object from the API."""
    if not isinstance(data, dict):
        raise GitHubError("Unexpected repository entry from the API")
    name = validate_repo_name(data.get("name"))
    owner = validate_login((data.get("owner") or {}).get("login"))
    if owner.lower() != login.lower():
        raise GitHubError(f"{owner}/{name} is not owned by {login}")
    default_branch = data.get("default_branch")
    return Repo(
        name=name,
        owner=owner,
        clone_url=validate_clone_url(data.get("clone_url"), owner, name),
        private=bool(data.get("private")),
        fork=bool(data.get("fork")),
        archived=bool(data.get("archived")),
        default_branch=default_branch if isinstance(default_branch, str) else None,
        size_kb=int(data.get("size") or 0),
    )


def skip_reason(repo: Repo, *, public_only: bool) -> str | None:
    if repo.fork:
        return "fork"
    if repo.archived:
        return "archived"
    if public_only and repo.private:
        return "private"
    return None


# --- client --------------------------------------------------------------------------


class _GitHubAPIAuth(AuthBase):
    """Attach the token only to requests for api.github.com.

    Using an auth object (rather than a session header) also stops ``requests`` from
    replacing the token with credentials from the user's ~/.netrc.
    """

    def __init__(self, token: str) -> None:
        self._token = token

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        _check_api_url(request.url or "")
        request.headers["Authorization"] = f"Bearer {self._token}"
        return request


def _error_message(response: requests.Response) -> str:
    try:
        payload = response.json()
        message = payload.get("message") if isinstance(payload, dict) else None
    except ValueError:
        message = None
    message = message or response.text[:200] or response.reason or ""
    return redact(message)


class GitHubClient:
    def __init__(self, token: str, session: requests.Session | None = None) -> None:
        self._session = session or requests.Session()
        self._auth = _GitHubAPIAuth(token)

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> GitHubClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _get(self, url: str, params: dict | None = None) -> requests.Response:
        _check_api_url(url)
        try:
            response = self._session.get(
                url,
                params=params,
                headers=_HEADERS,
                auth=self._auth,
                timeout=TIMEOUT,
                verify=True,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise GitHubError(f"Could not reach GitHub: {redact_exception(exc)}") from None
        self._raise_for_status(response)
        return response

    @staticmethod
    def _raise_for_status(response: requests.Response) -> None:
        status = response.status_code
        if status < 300:
            return
        if 300 <= status < 400:
            raise GitHubError(
                f"GitHub answered with a redirect ({status}); the repository may have "
                "been renamed or transferred."
            )
        message = _error_message(response)
        if status == 401:
            raise GitHubAuthError(
                "GitHub rejected the token (it may be expired or revoked). "
                "Run `gh auth login` or create a new token."
            )
        remaining = response.headers.get("X-RateLimit-Remaining")
        if status == 429 or (status == 403 and remaining == "0"):
            raise RateLimitError(_rate_limit_message(response))
        if status == 403 and "not accessible by integration" in message.lower():
            raise GitHubAuthError(ACTIONS_HELP)
        if status == 403:
            raise GitHubAuthError(f"GitHub refused access: {message}")
        if status == 404:
            raise NotFoundError(f"Not found: {message}")
        raise GitHubError(f"GitHub API error {status}: {message}")

    @staticmethod
    def _json(response: requests.Response) -> object:
        try:
            return response.json()
        except ValueError:
            raise GitHubError("GitHub returned a response that isn't valid JSON") from None

    # --- public API ------------------------------------------------------------------

    def check_token(self) -> TokenInfo:
        """Confirm the token works, and for classic/OAuth tokens that it can push."""
        response = self._get(f"{API_ROOT}/user")
        data = self._json(response)
        if not isinstance(data, dict):
            raise GitHubError("Unexpected response from GitHub for the current user")
        login = validate_login(data.get("login"))

        header = response.headers.get("X-OAuth-Scopes")
        if header is None:
            return TokenInfo(login=login, scopes=None)
        scopes = frozenset(s.strip() for s in header.split(",") if s.strip())
        if not scopes & {"repo", "public_repo"}:
            raise GitHubAuthError(
                "This token can't push to repositories: it needs the 'repo' scope (or "
                "'public_repo' for public repositories only). Prefer a fine-grained token "
                "with 'Contents: Read and write' (see README)."
            )
        return TokenInfo(login=login, scopes=scopes)

    def list_owned_repos(self, login: str, *, public_only: bool = False) -> RepoListing:
        """Every repository the user owns, minus forks, archived (and private) ones."""
        listing = RepoListing()
        url: str | None = f"{API_ROOT}/user/repos"
        params: dict | None = {
            "affiliation": "owner",
            "per_page": PER_PAGE,
            "sort": "full_name",
            "visibility": "public" if public_only else "all",
        }
        seen_urls: set[str] = set()
        for _ in range(MAX_PAGES):
            if url is None:
                return listing
            response = self._get(url, params)
            seen_urls.add(response.url)
            page = self._json(response)
            if not isinstance(page, list):
                raise GitHubError("Unexpected response from GitHub while listing repositories")
            for item in page:
                self._add_repo(listing, item, login, public_only=public_only)

            url = response.links.get("next", {}).get("url")
            params = None  # The "next" link already carries the query string.
            if url is not None:
                _check_api_url(url)
                if url in seen_urls:
                    raise GitHubError("GitHub returned a pagination loop while listing repos")
        raise GitHubError(f"Stopped listing repositories after {MAX_PAGES} pages")

    @staticmethod
    def _add_repo(listing: RepoListing, item: object, login: str, *, public_only: bool) -> None:
        raw_name = item.get("name") if isinstance(item, dict) else None
        label = raw_name if isinstance(raw_name, str) else repr(raw_name)
        try:
            repo = parse_repo(item, login)  # type: ignore[arg-type]
        except GitHubError as exc:
            listing.skipped.append((label, f"invalid: {exc}"))
            return
        reason = skip_reason(repo, public_only=public_only)
        if reason:
            listing.skipped.append((repo.name, reason))
        else:
            listing.repos.append(repo)

    def get_repo(self, login: str, name: str, *, public_only: bool = False) -> Repo:
        """Fetch one owned repository by name (for ``--repo``)."""
        name = validate_repo_name(name)
        login = validate_login(login)
        try:
            response = self._get(f"{API_ROOT}/repos/{login}/{name}")
        except NotFoundError:
            raise NotFoundError(
                f"Repository {login}/{name} was not found, or the token can't access it."
            ) from None
        repo = parse_repo(self._json(response), login)  # type: ignore[arg-type]
        reason = skip_reason(repo, public_only=public_only)
        if reason:
            raise GitHubError(f"{repo.full_name} is {_describe(reason)}; declaude skips those.")
        return repo


def _describe(reason: str) -> str:
    return {"fork": "a fork", "archived": "archived", "private": "private"}.get(reason, reason)


def _rate_limit_message(response: requests.Response) -> str:
    reset = response.headers.get("X-RateLimit-Reset")
    retry_after = response.headers.get("Retry-After")
    if reset and reset.isdigit():
        minutes = max(0, int(reset) - int(time.time())) // 60 + 1
        return f"GitHub API rate limit reached. Try again in about {minutes} minute(s)."
    if retry_after and retry_after.isdigit():
        return f"GitHub API rate limit reached. Try again in {retry_after} second(s)."
    return "GitHub API rate limit reached. Try again later."

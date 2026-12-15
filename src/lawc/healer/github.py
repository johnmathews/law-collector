"""The healer's GitHub App client: opens the repair agent's pull requests (W12).

Host-side only: the agent never sees GitHub or any GitHub credential. The worker signs a
JSON Web Token as the App (with `openssl`, from the private key's file, which no Python
code here reads), trades it for an installation token limited to this one repository
and to `contents` and `pull_requests` write, and then:

1. reads the base branch's commit and, for each file the patch touches, its contents
   there, and applies the patch to them (`lawc.healer.tools.apply_file_patch`: exact
   context, no fuzz, so a patch made against older code fails here instead of landing
   wrong);
2. writes one commit with those files on `heal/<source>/<incident>` (moving the branch if
   an earlier attempt made it);
3. opens a pull request from it, or updates the one already open for that branch, so an
   incident has at most one. An updated one follows the current result's draft state:
   REST cannot change it, so it goes through GitHub's GraphQL mutations
   `convertPullRequestToDraft` and `markPullRequestReadyForReview`.

It never merges. No method calls a merge endpoint, `_request` refuses any `PUT`, any path
that names a merge and any GraphQL request but those two mutations, and branch
protection on `main` requires a review besides (docs/repair-agent.md §10).
"""

import asyncio
import base64
import json
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol, Self
from urllib.parse import quote

import httpx2

from lawc.config import Settings
from lawc.healer.tools import FilePatch, PatchRefusedError, apply_file_patch

log = logging.getLogger(__name__)

API_VERSION = "2022-11-28"
USER_AGENT = "law-collector-healer"
MAX_BODY = 60_000  # GitHub refuses a pull request body over 65,536 characters
JWT_LIFETIME = 540  # seconds; GitHub allows at most 600
_BRANCH = re.compile(r"^heal/[a-z][a-z0-9_]*/[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MERGE = re.compile(r"/merges?(?:/|$)")
_TO_DRAFT = (
    "mutation($id: ID!) { convertPullRequestToDraft(input: {pullRequestId: $id}) "
    "{ pullRequest { isDraft } } }"
)
_TO_READY = (
    "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
    "{ pullRequest { isDraft } } }"
)
_GRAPHQL_ALLOWED = frozenset({_TO_DRAFT, _TO_READY})
"""The only GraphQL requests the App sends: a pull request's draft state, nothing else."""


class GitHubError(RuntimeError):
    """A GitHub API call failed. Carries the status and GitHub's message, never a token."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class JwtSigner(Protocol):
    """Signs the App's JWT with RS256 (RSA PKCS#1 v1.5 over SHA-256)."""

    async def sign(self, message: bytes) -> bytes: ...


class OpenSSLSigner:
    """`openssl dgst -sha256 -sign <key file>`: the key stays in its file.

    The worker image (python:3.13-slim-trixie) ships `openssl`. The key file is the PEM
    GitHub lets the owner download when they create the App.
    """

    def __init__(self, key_file: Path, *, executable: str = "openssl", timeout: float = 10) -> None:
        self.key_file = key_file
        self.executable = executable
        self.timeout = timeout

    async def sign(self, message: bytes) -> bytes:
        if not self.key_file.is_file():
            msg = f"the GitHub App's private key file {self.key_file} does not exist"
            raise GitHubError(msg)
        process = await asyncio.create_subprocess_exec(
            self.executable,
            "dgst",
            "-sha256",
            "-sign",
            str(self.key_file),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            signature, error = await asyncio.wait_for(process.communicate(message), self.timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            msg = "openssl did not sign the GitHub App's token in time"
            raise GitHubError(msg) from None
        if process.returncode != 0 or not signature:
            detail = error.decode("utf-8", errors="replace").strip()[-300:]
            msg = f"openssl could not sign with the GitHub App's key: {detail}"
            raise GitHubError(msg)
        return signature


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


async def app_jwt(app_id: str, signer: JwtSigner, *, now: float) -> str:
    """The App's JWT: issued a minute in the past (clock drift), valid for nine minutes."""
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = {"iat": int(now) - 60, "exp": int(now) + JWT_LIFETIME, "iss": app_id}
    payload = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    return f"{header}.{payload}.{_b64url(await signer.sign(signing_input))}"


def branch_name(source_key: str, incident_key: str) -> str:
    """`heal/<source>/<incident>`: the one branch an incident's fixes go on."""
    name = f"heal/{source_key}/{incident_key}"
    if not _BRANCH.match(name):
        msg = f"invalid branch name {name!r}"
        raise ValueError(msg)
    return name


@dataclass(frozen=True)
class PullRequest:
    """The incident's pull request. `created` is False when an open one was updated."""

    number: int
    url: str
    branch: str
    head_sha: str
    created: bool


class PullRequestOpener(Protocol):
    """What the driver needs from GitHub (`GitHubApp`, or a test double)."""

    async def open_pull_request(
        self,
        *,
        branch: str,
        patches: Sequence[FilePatch],
        title: str,
        body: str,
        commit_message: str,
        draft: bool = False,
    ) -> PullRequest: ...


class GitHubApp:
    """A GitHub App installation on one repository. Use as an async context manager.

    `transport` is for tests (`httpx2.MockTransport`); `clock` gives Unix time.
    """

    def __init__(
        self,
        *,
        app_id: str,
        installation_id: str,
        signer: JwtSigner,
        repository: str,
        base_branch: str = "main",
        api_url: str = "https://api.github.com",
        transport: httpx2.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        timeout: float = 30,
    ) -> None:
        if not (app_id.isdigit() and installation_id.isdigit()):
            msg = "the GitHub App id and installation id are numbers"
            raise ValueError(msg)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            msg = f"invalid repository {repository!r}; expected owner/name"
            raise ValueError(msg)
        self.app_id = app_id
        self.installation_id = installation_id
        self.signer = signer
        self.repository = repository
        self.owner, self.name = repository.split("/")
        self.base_branch = base_branch
        # GitHub.com serves GraphQL at /graphql; GitHub Enterprise Server at /api/graphql
        # beside its REST API's /api/v3.
        root = api_url.rstrip("/")
        self.graphql_url = (
            root.removesuffix("/api/v3") + "/api/graphql"
            if root.endswith("/api/v3")
            else root + "/graphql"
        )
        self._clock = clock
        self._client = httpx2.AsyncClient(
            base_url=api_url,
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": USER_AGENT,
            },
        )
        self._token: str | None = None
        self._token_expires = 0.0

    @classmethod
    def from_settings(
        cls, settings: Settings, *, transport: httpx2.AsyncBaseTransport | None = None
    ) -> Self | None:
        """The App the settings describe, or None when it is not set up."""
        if not settings.github_app_configured:
            return None
        return cls(
            app_id=settings.healer_github_app_id,
            installation_id=settings.healer_github_installation_id,
            signer=OpenSSLSigner(Path(settings.healer_github_app_private_key_file)),
            repository=settings.healer_github_repository,
            base_branch=settings.healer_github_base_branch,
            api_url=settings.healer_github_api_url,
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- HTTP --------------------------------------------------------------------- #

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        allow: Sequence[int] = (),
    ) -> httpx2.Response:
        if _MERGE.search(path) or method == "PUT":
            # Nothing here merges, ever: branch protection and a person decide that.
            msg = f"refused: {method} {path} could merge a pull request"
            raise GitHubError(msg)
        if path == self.graphql_url and (
            method != "POST" or json_body is None or json_body.get("query") not in _GRAPHQL_ALLOWED
        ):
            # GraphQL can do anything the token can, merging included: only the two
            # draft-state mutations, as fixed strings, are ever sent.
            msg = "refused: a GraphQL request other than a pull request's draft state"
            raise GitHubError(msg)
        headers = {"Authorization": f"Bearer {token or await self._installation_token()}"}
        try:
            response = await self._client.request(
                method, path, headers=headers, json=json_body, params=params
            )
        except httpx2.HTTPError as error:
            msg = f"GitHub {method} {path} failed: {type(error).__name__}"
            raise GitHubError(msg) from None
        if response.is_success or response.status_code in allow:
            return response
        msg = f"GitHub {method} {path} answered {response.status_code}: {_message(response)}"
        raise GitHubError(msg, status=response.status_code)

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        return (await self._request(method, path, **kwargs)).json()

    async def _installation_token(self) -> str:
        """A token for this repository only, with contents and pull requests write."""
        now = self._clock()
        if self._token is not None and now < self._token_expires - 60:
            return self._token
        jwt = await app_jwt(self.app_id, self.signer, now=now)
        data = await self._json(
            "POST",
            f"/app/installations/{self.installation_id}/access_tokens",
            token=jwt,
            json_body={
                "repositories": [self.name],
                "permissions": {"contents": "write", "pull_requests": "write"},
            },
        )
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            msg = "GitHub returned no installation token"
            raise GitHubError(msg)
        self._token = token
        self._token_expires = now + 3600  # GitHub's installation tokens last an hour
        return token

    # --- the pull request --------------------------------------------------------- #

    @property
    def _repo(self) -> str:
        return f"/repos/{self.owner}/{self.name}"

    async def _file_at(self, path: str, ref: str) -> str | None:
        """A file's text at commit `ref`, or None if it does not exist there."""
        response = await self._request(
            "GET", f"{self._repo}/contents/{quote(path)}", params={"ref": ref}, allow=(404,)
        )
        if response.status_code == 404:
            return None
        data = response.json()
        if not isinstance(data, dict) or data.get("type") != "file":
            msg = f"{path} is not a file on {self.base_branch}"
            raise GitHubError(msg)
        if data.get("encoding") == "base64":
            raw = base64.b64decode(str(data.get("content", "")))
        else:  # over 1 MB: the contents API leaves the content out; the blobs API has it
            blob = await self._json("GET", f"{self._repo}/git/blobs/{data['sha']}")
            raw = base64.b64decode(str(blob.get("content", "")))
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            msg = f"{path} on {self.base_branch} is not UTF-8 text"
            raise GitHubError(msg) from None

    async def open_pull_request(
        self,
        *,
        branch: str,
        patches: Sequence[FilePatch],
        title: str,
        body: str,
        commit_message: str,
        draft: bool = False,
    ) -> PullRequest:
        """Commit `patches` on `branch` from the base branch, then open or update its PR.

        Raises GitHubError for an API failure, PatchRefusedError when the patch does not
        apply to the base branch as it is now.
        """
        if not _BRANCH.match(branch):
            msg = f"refused: {branch!r} is not a heal/<source>/<incident> branch"
            raise GitHubError(msg)
        if not patches:
            msg = "refused: the patch changes no file"
            raise PatchRefusedError(msg)
        base = await self._json("GET", f"{self._repo}/git/ref/heads/{quote(self.base_branch)}")
        base_sha = str(base["object"]["sha"])
        base_commit = await self._json("GET", f"{self._repo}/git/commits/{base_sha}")
        tree: list[dict[str, Any]] = []
        for patch in patches:
            new = apply_file_patch(await self._file_at(patch.path, base_sha), patch)
            entry: dict[str, Any] = {"path": patch.path, "mode": "100644", "type": "blob"}
            tree.append(entry | ({"sha": None} if new is None else {"content": new}))
        new_tree = await self._json(
            "POST",
            f"{self._repo}/git/trees",
            json_body={"base_tree": base_commit["tree"]["sha"], "tree": tree},
        )
        commit = await self._json(
            "POST",
            f"{self._repo}/git/commits",
            json_body={"message": commit_message, "tree": new_tree["sha"], "parents": [base_sha]},
        )
        head_sha = str(commit["sha"])
        created_ref = await self._request(
            "POST",
            f"{self._repo}/git/refs",
            json_body={"ref": f"refs/heads/{branch}", "sha": head_sha},
            allow=(422,),
        )
        if created_ref.status_code == 422:  # an earlier attempt made the branch: move it
            await self._request(
                "PATCH",
                f"{self._repo}/git/refs/heads/{quote(branch)}",
                json_body={"sha": head_sha, "force": True},
            )
        body = body if len(body) <= MAX_BODY else body[: MAX_BODY - 20] + "\n\n(cut)\n"
        existing = await self._json(
            "GET",
            f"{self._repo}/pulls",
            params={"head": f"{self.owner}:{branch}", "state": "open"},
        )
        if isinstance(existing, list) and existing:
            number = int(existing[0]["number"])
            updated = await self._json(
                "PATCH", f"{self._repo}/pulls/{number}", json_body={"title": title, "body": body}
            )
            if bool(existing[0].get("draft")) != draft:
                await self._set_draft(existing[0], draft=draft)
            result = PullRequest(number, str(updated["html_url"]), branch, head_sha, False)
        else:
            created = await self._json(
                "POST",
                f"{self._repo}/pulls",
                json_body={
                    "title": title,
                    "head": branch,
                    "base": self.base_branch,
                    "body": body,
                    "draft": draft,
                    "maintainer_can_modify": True,
                },
            )
            result = PullRequest(
                int(created["number"]), str(created["html_url"]), branch, head_sha, True
            )
        log.info(
            "heal pull request %s",
            "opened" if result.created else "updated",
            extra={"branch": branch, "pull_request": result.number, "draft": draft},
        )
        return result

    async def _set_draft(self, pull: Mapping[str, Any], *, draft: bool) -> None:
        """Make an open pull request a draft, or ready for review (GraphQL: REST cannot)."""
        query = _TO_DRAFT if draft else _TO_READY
        data = await self._json(
            "POST",
            self.graphql_url,
            json_body={"query": query, "variables": {"id": str(pull["node_id"])}},
        )
        errors = data.get("errors") if isinstance(data, dict) else None
        if errors or not isinstance(data, dict) or not data.get("data"):
            first = errors[0].get("message") if isinstance(errors, list) and errors else None
            change = "a draft" if draft else "ready for review"
            msg = f"GitHub could not make pull request {pull.get('number')} {change}: {first}"
            raise GitHubError(str(msg)[:300])
        log.info(
            "heal pull request %s",
            "made a draft" if draft else "marked ready for review",
            extra={"pull_request": pull.get("number")},
        )


def _message(response: httpx2.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(data, dict) and isinstance(data.get("message"), str):
        return str(data["message"])[:200]
    return "no message"

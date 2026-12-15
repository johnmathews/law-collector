"""The healer's GitHub App client (lawc.healer.github), against a fake GitHub.

No request leaves the machine: `FakeGitHub` is an `httpx2.MockTransport` handler that
keeps refs, files and pull requests in memory and records every request, so a test can
show what was (and was not) called. tests/healer/test_driver.py uses it too. The JWT test
signs with a throwaway RSA key that `openssl` makes in a temporary folder; no key is in
the repository. Every token here is an obvious fake.
"""

import base64
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import ValidationError

from lawc.config import Settings
from lawc.healer.github import (
    GitHubApp,
    GitHubError,
    OpenSSLSigner,
    app_jwt,
    branch_name,
)
from lawc.healer.tools import PatchRefusedError, parse_patch

OWNER, NAME = "example-owner", "law-collector"
REPO = f"/repos/{OWNER}/{NAME}"
BASE_SHA = "b" * 40
FAKE_TOKEN = "fake-installation-token-for-tests"
COLLECTOR = "src/lawc/collectors/toy_source/collector.py"
BRANCH = "heal/toy_source/20261215-abcdef"


class FakeSigner:
    """Stands in for `openssl`: the JWT's signature is not checked by the fake."""

    async def sign(self, message: bytes) -> bytes:
        return b"fake-signature:" + message[:8]


@dataclass
class FakeGitHub:
    """Enough of GitHub's REST API for one repository, in memory."""

    files: dict[str, str] = field(default_factory=dict)
    refs: dict[str, str] = field(default_factory=dict)
    pulls: list[dict[str, Any]] = field(default_factory=list)
    trees: list[dict[str, Any]] = field(default_factory=list)
    commits: list[dict[str, Any]] = field(default_factory=list)
    requests: list[httpx2.Request] = field(default_factory=list)
    token_requests: list[dict[str, Any]] = field(default_factory=list)
    graphql: list[dict[str, Any]] = field(default_factory=list)
    fail: dict[tuple[str, str], int] = field(default_factory=dict)

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self)

    def calls(self, method: str, pattern: str) -> list[httpx2.Request]:
        return [r for r in self.requests if r.method == method and re.search(pattern, r.url.path)]

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        method, path = request.method, request.url.path
        auth = request.headers.get("authorization", "")
        if (method, path) in self.fail:
            return httpx2.Response(self.fail[method, path], json={"message": "refused by fake"})
        if not auth.startswith("Bearer "):
            return httpx2.Response(401, json={"message": "no credentials"})
        body = json.loads(request.content) if request.content else {}
        if method == "POST" and path.startswith("/app/installations/"):
            assert auth.count(".") == 2, "the token request must carry the App's JWT"
            self.token_requests.append(body)
            return httpx2.Response(201, json={"token": FAKE_TOKEN, "expires_at": "2099-01-01"})
        if auth != f"Bearer {FAKE_TOKEN}":
            return httpx2.Response(401, json={"message": "bad installation token"})
        if method == "GET" and path == f"{REPO}/git/ref/heads/main":
            return httpx2.Response(200, json={"object": {"sha": BASE_SHA}})
        if method == "GET" and path == f"{REPO}/git/commits/{BASE_SHA}":
            return httpx2.Response(200, json={"sha": BASE_SHA, "tree": {"sha": "t" * 40}})
        if method == "GET" and path.startswith(f"{REPO}/contents/"):
            assert request.url.params.get("ref") == BASE_SHA
            name = path.removeprefix(f"{REPO}/contents/")
            if name not in self.files:
                return httpx2.Response(404, json={"message": "Not Found"})
            content = base64.b64encode(self.files[name].encode()).decode()
            return httpx2.Response(
                200, json={"type": "file", "encoding": "base64", "content": content, "sha": "x"}
            )
        if method == "POST" and path == f"{REPO}/git/trees":
            self.trees.append(body)
            return httpx2.Response(201, json={"sha": f"{len(self.trees):040x}"})
        if method == "POST" and path == f"{REPO}/git/commits":
            self.commits.append(body)
            return httpx2.Response(201, json={"sha": f"c{len(self.commits):039x}"})
        if method == "POST" and path == f"{REPO}/git/refs":
            ref = body["ref"].removeprefix("refs/heads/")
            if ref in self.refs:
                return httpx2.Response(422, json={"message": "Reference already exists"})
            self.refs[ref] = body["sha"]
            return httpx2.Response(201, json={"ref": body["ref"]})
        if method == "PATCH" and path.startswith(f"{REPO}/git/refs/heads/"):
            ref = path.removeprefix(f"{REPO}/git/refs/heads/")
            assert body.get("force") is True
            self.refs[ref] = body["sha"]
            return httpx2.Response(200, json={})
        if method == "GET" and path == f"{REPO}/pulls":
            head = request.url.params.get("head", "")
            found = [p for p in self.pulls if f"{OWNER}:{p['head']}" == head and p["open"]]
            return httpx2.Response(200, json=found)
        if method == "POST" and path == f"{REPO}/pulls":
            number = len(self.pulls) + 1
            pull = body | {
                "number": number,
                "node_id": f"PR_fake{number}",
                "html_url": f"https://github.example.test/{OWNER}/{NAME}/pull/{number}",
                "open": True,
            }
            self.pulls.append(pull)
            return httpx2.Response(201, json=pull)
        if method == "PATCH" and (m := re.fullmatch(rf"{REPO}/pulls/(\d+)", path)):
            pull = self.pulls[int(m[1]) - 1]
            assert "draft" not in body, "REST cannot change a pull request's draft state"
            pull.update(body)
            return httpx2.Response(200, json=pull)
        if method == "POST" and path == "/graphql":
            # GitHub's documented way to change a pull request's draft state.
            self.graphql.append(body)
            node = body["variables"]["id"]
            found = [p for p in self.pulls if p["node_id"] == node]
            if not found:
                message = f"Could not resolve to a node with the global id of '{node}'"
                return httpx2.Response(200, json={"errors": [{"message": message}]})
            (pull,) = found
            for mutation, draft in (
                ("convertPullRequestToDraft", True),
                ("markPullRequestReadyForReview", False),
            ):
                if f"{mutation}(input:" in body["query"]:
                    pull["draft"] = draft
                    data = {mutation: {"pullRequest": {"isDraft": draft}}}
                    return httpx2.Response(200, json={"data": data})
            return httpx2.Response(200, json={"errors": [{"message": "unknown mutation"}]})
        return httpx2.Response(404, json={"message": f"the fake has no {method} {path}"})


def make_app(fake: FakeGitHub, **kwargs: Any) -> GitHubApp:
    return GitHubApp(
        app_id="123456",
        installation_id="7890123",
        signer=FakeSigner(),
        repository=f"{OWNER}/{NAME}",
        api_url="https://api.github.example.test",
        transport=fake.transport(),
        clock=lambda: 1_800_000_000.0,
        **kwargs,
    )


def diff(old: str, new: str, path: str = COLLECTOR) -> str:
    return f"--- a/{path}\n+++ b/{path}\n@@ -1,3 +1,3 @@\n first\n-{old}\n+{new}\n last\n"


@pytest.fixture
def fake() -> FakeGitHub:
    return FakeGitHub(files={COLLECTOR: "first\nold\nlast\n"})


async def open_pr(app: GitHubApp, patch_text: str, **kwargs: Any) -> Any:
    return await app.open_pull_request(
        branch=kwargs.pop("branch", BRANCH),
        patches=parse_patch(patch_text, "toy_source"),
        title="Heal toy_source: incident 20261215-abcdef",
        body=kwargs.pop("body", "## Evidence report\n\nThe feed renamed a field."),
        commit_message="Heal toy_source",
        **kwargs,
    )


async def test_a_patch_becomes_one_commit_one_branch_and_one_pull_request(
    fake: FakeGitHub,
) -> None:
    async with make_app(fake) as app:
        pull = await open_pr(app, diff("old", "new"))

    assert pull.created is True
    assert pull.number == 1
    assert pull.branch == BRANCH
    assert fake.refs == {BRANCH: pull.head_sha}
    (tree,) = fake.trees
    assert tree["base_tree"] == "t" * 40
    assert tree["tree"] == [
        {"path": COLLECTOR, "mode": "100644", "type": "blob", "content": "first\nnew\nlast\n"}
    ]
    (commit,) = fake.commits
    assert commit["parents"] == [BASE_SHA]
    (pr,) = fake.pulls
    assert pr["head"] == BRANCH
    assert pr["base"] == "main"
    assert pr["draft"] is False
    assert "The feed renamed a field." in pr["body"]


async def test_the_token_is_for_this_repository_and_two_permissions_only(
    fake: FakeGitHub,
) -> None:
    async with make_app(fake) as app:
        await open_pr(app, diff("old", "new"))
        await open_pr(app, diff("old", "newer"))
    assert fake.token_requests == [
        {"repositories": [NAME], "permissions": {"contents": "write", "pull_requests": "write"}}
    ]  # once: the token is reused while it is valid
    (token_call,) = fake.calls("POST", r"^/app/installations/7890123/access_tokens$")
    assert token_call.headers["X-GitHub-Api-Version"] == "2022-11-28"


async def test_it_never_merges(fake: FakeGitHub) -> None:
    async with make_app(fake) as app:
        await open_pr(app, diff("old", "new"))
        before = len(fake.requests)
        for method, path in [
            ("PUT", f"{REPO}/pulls/1/merge"),
            ("POST", f"{REPO}/merges"),
            ("PUT", f"{REPO}/contents/{COLLECTOR}"),
        ]:
            with pytest.raises(GitHubError, match="refused"):
                await app._request(method, path)
        # GraphQL: only the two draft-state mutations, never a merge or anything else.
        for query in [
            "mutation { mergePullRequest(input: {pullRequestId: $id}) { clientMutationId } }",
            "mutation { enablePullRequestAutoMerge(input: {}) { clientMutationId } }",
            "query { viewer { login } }",
        ]:
            with pytest.raises(GitHubError, match="refused"):
                await app._request("POST", app.graphql_url, json_body={"query": query})
    assert len(fake.requests) == before
    assert not [r for r in fake.requests if "merge" in r.url.path or r.method == "PUT"]


async def test_a_second_attempt_moves_the_branch_and_updates_the_same_pr(
    fake: FakeGitHub,
) -> None:
    async with make_app(fake) as app:
        first = await open_pr(app, diff("old", "new"))
        second = await open_pr(app, diff("old", "newer"), body="attempt two")

    assert second.created is False
    assert second.number == first.number
    assert len(fake.pulls) == 1
    assert fake.pulls[0]["body"] == "attempt two"
    assert fake.refs[BRANCH] == second.head_sha != first.head_sha
    assert len(fake.calls("PATCH", r"/git/refs/heads/heal/toy_source/")) == 1


async def test_a_partial_fix_opens_a_draft(fake: FakeGitHub) -> None:
    async with make_app(fake) as app:
        await open_pr(app, diff("old", "new"), draft=True)
    assert fake.pulls[0]["draft"] is True


async def test_an_updated_pull_request_follows_the_current_draft_state(
    fake: FakeGitHub,
) -> None:
    # A retry's result decides: a full fix is ready for review, a partial one a draft.
    async with make_app(fake) as app:
        await open_pr(app, diff("old", "new"))
        assert fake.pulls[0]["draft"] is False
        await open_pr(app, diff("old", "newer"), draft=True)  # ready -> draft
        assert fake.pulls[0]["draft"] is True
        await open_pr(app, diff("old", "newest"), draft=True)  # draft -> draft: no call
        await open_pr(app, diff("old", "new"))  # draft -> ready
        assert fake.pulls[0]["draft"] is False
    assert len(fake.pulls) == 1
    assert [call["variables"] for call in fake.graphql] == [{"id": "PR_fake1"}] * 2
    assert "convertPullRequestToDraft(input:" in fake.graphql[0]["query"]
    assert "markPullRequestReadyForReview(input:" in fake.graphql[1]["query"]
    no_merge = [r for r in fake.requests if "merge" in r.url.path or r.method == "PUT"]
    assert no_merge == []


async def test_a_graphql_error_on_the_draft_state_is_a_github_error(fake: FakeGitHub) -> None:
    # GraphQL answers 200 with "errors": that is a failure too, with GitHub's message.
    async with make_app(fake) as app:
        with pytest.raises(GitHubError, match="Could not resolve to a node"):
            await app._set_draft({"node_id": "PR_missing", "number": 9}, draft=True)


async def test_a_patch_made_against_other_code_is_refused_before_anything_is_written(
    fake: FakeGitHub,
) -> None:
    fake.files[COLLECTOR] = "first\nchanged on main since\nlast\n"
    async with make_app(fake) as app:
        with pytest.raises(PatchRefusedError, match="does not match"):
            await open_pr(app, diff("old", "new"))
    assert not fake.trees
    assert not fake.refs
    assert not fake.pulls


async def test_new_and_deleted_files_go_into_the_tree(fake: FakeGitHub) -> None:
    new_file = "src/lawc/collectors/toy_source/fixtures/new.raw.json"
    patch_text = (
        f"--- /dev/null\n+++ b/{new_file}\n@@ -0,0 +1,1 @@\n+{{}}\n"
        f"--- a/{COLLECTOR}\n+++ /dev/null\n@@ -1,3 +0,0 @@\n-first\n-old\n-last\n"
    )
    async with make_app(fake) as app:
        await open_pr(app, patch_text)
    assert fake.trees[0]["tree"] == [
        {"path": new_file, "mode": "100644", "type": "blob", "content": "{}\n"},
        {"path": COLLECTOR, "mode": "100644", "type": "blob", "sha": None},
    ]


async def test_only_heal_branches_are_written(fake: FakeGitHub) -> None:
    async with make_app(fake) as app:
        for branch in ["main", "heal/toy_source", "heal/../main", "feature/x"]:
            with pytest.raises(GitHubError, match="heal/<source>/<incident>"):
                await open_pr(app, diff("old", "new"), branch=branch)
    assert not fake.requests
    assert branch_name("toy_source", "20261215-abcdef") == BRANCH
    with pytest.raises(ValueError, match="invalid branch"):
        branch_name("toy_source", "../main")


async def test_an_api_error_names_the_call_and_never_the_token(fake: FakeGitHub) -> None:
    fake.fail["POST", f"{REPO}/pulls"] = 403
    async with make_app(fake) as app:
        with pytest.raises(GitHubError) as caught:
            await open_pr(app, diff("old", "new"))
    assert caught.value.status == 403
    assert "POST" in str(caught.value)
    assert "refused by fake" in str(caught.value)
    assert FAKE_TOKEN not in str(caught.value)


async def test_a_network_failure_is_a_github_error(fake: FakeGitHub) -> None:
    def broken(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route", request=request)

    app = GitHubApp(
        app_id="1",
        installation_id="2",
        signer=FakeSigner(),
        repository=f"{OWNER}/{NAME}",
        transport=httpx2.MockTransport(broken),
    )
    async with app:
        with pytest.raises(GitHubError, match="ConnectError"):
            await open_pr(app, diff("old", "new"))


# --- the App's JWT -------------------------------------------------------------- #


def _b64decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


async def test_the_jwt_carries_the_app_id_and_a_short_lifetime() -> None:
    token = await app_jwt("123456", FakeSigner(), now=1_800_000_000)
    header, claims, signature = token.split(".")
    assert json.loads(_b64decode(header)) == {"alg": "RS256", "typ": "JWT"}
    assert json.loads(_b64decode(claims)) == {
        "iat": 1_800_000_000 - 60,
        "exp": 1_800_000_000 + 540,
        "iss": "123456",
    }
    assert _b64decode(signature).startswith(b"fake-signature:")


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not installed")
async def test_openssl_signs_a_jwt_that_verifies(tmp_path: Path) -> None:
    key, public = tmp_path / "app.pem", tmp_path / "app.pub.pem"
    subprocess.run(  # noqa: S603 - fixed arguments, a throwaway key for this test
        ["openssl", "genrsa", "-out", str(key), "2048"],  # noqa: S607
        check=True,
        capture_output=True,
    )
    subprocess.run(  # noqa: S603
        ["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(public)],  # noqa: S607
        check=True,
        capture_output=True,
    )
    token = await app_jwt("123456", OpenSSLSigner(key), now=1_800_000_000)
    header, claims, signature = token.split(".")
    (tmp_path / "input").write_bytes(f"{header}.{claims}".encode())
    (tmp_path / "sig").write_bytes(_b64decode(signature))
    verified = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "openssl",
            "dgst",
            "-sha256",
            "-verify",
            str(public),
            "-signature",
            str(tmp_path / "sig"),
            str(tmp_path / "input"),
        ],
        capture_output=True,
        check=False,
    )
    assert verified.returncode == 0, verified.stderr


async def test_a_missing_key_file_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(GitHubError, match="does not exist"):
        await OpenSSLSigner(tmp_path / "missing.pem").sign(b"x")


async def test_an_unreadable_key_fails_without_echoing_it(tmp_path: Path) -> None:
    key = tmp_path / "bad.pem"
    key.write_text("not a key\n")
    with pytest.raises(GitHubError, match="could not sign"):
        await OpenSSLSigner(key).sign(b"x")


# --- settings -------------------------------------------------------------------- #


def test_the_app_is_off_until_all_three_settings_are_given(tmp_path: Path) -> None:
    assert GitHubApp.from_settings(Settings(_env_file=None)) is None
    with pytest.raises(ValidationError, match="missing: LAWC_HEALER_GITHUB_INSTALLATION_ID"):
        Settings(
            _env_file=None,
            healer_github_app_id="1",
            healer_github_app_private_key_file=str(tmp_path / "k.pem"),
        )
    with pytest.raises(ValidationError, match="must be a number"):
        Settings(
            _env_file=None,
            healer_github_app_id="abc",
            healer_github_installation_id="2",
            healer_github_app_private_key_file=str(tmp_path / "k.pem"),
        )
    settings = Settings(
        _env_file=None,
        healer_github_app_id="1",
        healer_github_installation_id="2",
        healer_github_app_private_key_file=str(tmp_path / "k.pem"),
    )
    app = GitHubApp.from_settings(settings)
    assert app is not None
    assert app.repository == "johnmathews/law-collector"
    assert isinstance(app.signer, OpenSSLSigner)
    assert app.signer.key_file == tmp_path / "k.pem"


def test_the_constructor_checks_its_ids_and_repository() -> None:
    with pytest.raises(ValueError, match="numbers"):
        GitHubApp(app_id="x", installation_id="1", signer=FakeSigner(), repository="a/b")
    with pytest.raises(ValueError, match="owner/name"):
        GitHubApp(app_id="1", installation_id="1", signer=FakeSigner(), repository="a/b/c")

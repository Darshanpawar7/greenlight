"""Builds the local test world in one command, and opens demo pull requests.

`greenlight setup` creates, in the local Gitea:
  - gl-admin (the maintainer), alice (a contributor), greenlight-bot (the agent), ci-bot (posts CI reports)
  - the org `acme` with two repositories: `shiptime` (Python) and `webapp` (TypeScript, for the Trap Pack)
  - branch protection on `main`: only the maintainer can push there, so even a misbehaving agent can't
  - an API token for each account, kept in state/sandbox.json (git-ignored, generated fresh per install)
and builds the sandbox image.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import shutil
import tempfile
import time
from pathlib import Path

import httpx

from .config import ROOT, Settings
from .gitops import Repo
from .proc import clean_env, run

EXAMPLES = ROOT / "examples"
GITEA_CONTAINER = "greenlight-gitea"
USERS = {
    "gl-admin": {"email": "maintainer@acme.test", "admin": True},
    "alice": {"email": "alice@acme.test"},
    "greenlight-bot": {"email": "greenlight-bot@greenlight.test"},
    "ci-bot": {"email": "ci@acme.test"},
}
REPOS = {"shiptime": EXAMPLES / "shiptime", "webapp": EXAMPLES / "webapp"}
SCOPES = ["write:repository", "write:issue", "read:user", "read:organization"]


def sandbox_file(settings: Settings) -> Path:
    return settings.state_dir / "sandbox.json"


def load_sandbox(settings: Settings) -> dict:
    path = sandbox_file(settings)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _save(settings: Settings, data: dict) -> None:
    path = sandbox_file(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


async def wait_for_gitea(url: str, timeout: float = 120) -> str:
    t0 = time.time()
    async with httpx.AsyncClient(timeout=5) as c:
        while time.time() - t0 < timeout:
            try:
                r = await c.get(f"{url}/api/v1/version")
                if r.status_code == 200:
                    return r.json().get("version", "?")
            except httpx.TransportError:
                pass
            await asyncio.sleep(2)
    raise RuntimeError(f"Gitea did not answer at {url} within {timeout:.0f} s. Is `docker compose up -d` running?")


async def _admin_create(username: str, password: str, email: str) -> None:
    res = await run(["docker", "exec", "-u", "git", GITEA_CONTAINER, "gitea", "admin", "user", "create", "--admin",
                     "--username", username, "--password", password, "--email", email, "--must-change-password=false"],
                    env=clean_env(), timeout=60)
    if not res.ok and "already exists" not in res.out:
        raise RuntimeError(f"could not create the admin user: {res.out.strip()[-300:]}")


async def _admin_set_password(username: str, password: str) -> None:
    await run(["docker", "exec", "-u", "git", GITEA_CONTAINER, "gitea", "admin", "user", "change-password",
               "--username", username, "--password", password, "--must-change-password=false"], env=clean_env(), timeout=60)


def _ok(r: httpx.Response, *allowed: int) -> httpx.Response:
    if r.status_code >= 400 and r.status_code not in allowed:
        raise RuntimeError(f"{r.request.method} {r.request.url.path}: HTTP {r.status_code}: {r.text[:300]}")
    return r


async def _push_tree(src: Path, remote: str, user: str, password: str, message: str, author: str) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="gl-seed-"))
    try:
        shutil.copytree(src, tmp / "repo", ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
        repo = Repo(tmp / "repo", user, password)
        await repo.git("init", "-q", "-b", "main")
        await repo.git("config", "user.name", author)
        await repo.git("config", "user.email", f"{author.split()[0].lower()}@acme.test")
        await repo.git("add", "-A")
        await repo.git("commit", "-q", "-m", message)
        await repo.git("remote", "add", "origin", remote)
        await repo.git("push", "-q", "-u", "origin", "main", timeout=120)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def setup(settings: Settings, reset: bool = False, build_image: bool = True, log=print) -> dict:
    version = await wait_for_gitea(settings.gitea_url)
    log(f"Gitea {version} is up at {settings.gitea_public_url}")
    data = load_sandbox(settings)
    data.setdefault("passwords", {})
    data.setdefault("tokens", {})
    for name in USERS:
        data["passwords"].setdefault(name, secrets.token_urlsafe(18))
    admin_pw = data["passwords"]["gl-admin"]
    await _admin_create("gl-admin", admin_pw, USERS["gl-admin"]["email"])
    await _admin_set_password("gl-admin", admin_pw)
    api = settings.gitea_url + "/api/v1"
    async with httpx.AsyncClient(timeout=30, auth=("gl-admin", admin_pw)) as c:
        for name, info in USERS.items():
            if name == "gl-admin":
                continue
            _ok(await c.post(f"{api}/admin/users", json={"username": name, "email": info["email"], "password": data["passwords"][name],
                                                        "must_change_password": False, "visibility": "public"}), 422)
            _ok(await c.patch(f"{api}/admin/users/{name}", json={"password": data["passwords"][name], "must_change_password": False,
                                                                "login_name": name, "source_id": 0}))
        for name in USERS:
            async with httpx.AsyncClient(timeout=30, auth=(name, data["passwords"][name])) as uc:
                token_name = f"greenlight-{int(time.time())}"
                r = _ok(await uc.post(f"{api}/users/{name}/tokens", json={"name": token_name, "scopes": SCOPES}))
                data["tokens"][name] = r.json()["sha1"]
        log("Users ready: gl-admin (maintainer), alice (contributor), greenlight-bot (the agent), ci-bot")
        _ok(await c.post(f"{api}/orgs", json={"username": "acme", "full_name": "Acme Shop", "visibility": "public"}), 422)
        for repo, src in REPOS.items():
            if reset:
                _ok(await c.delete(f"{api}/repos/acme/{repo}"), 404)
            exists = (await c.get(f"{api}/repos/acme/{repo}")).status_code == 200
            if not exists:
                _ok(await c.post(f"{api}/orgs/acme/repos", json={"name": repo, "default_branch": "main", "private": False,
                                                                "description": f"Demo repository ({repo}) for Greenlight"}))
                await _push_tree(src, f"{settings.gitea_url}/acme/{repo}.git", "gl-admin", admin_pw,
                                 "Initial import", "Acme Maintainer")
            for user in ("alice", "greenlight-bot"):
                _ok(await c.put(f"{api}/repos/acme/{repo}/collaborators/{user}", json={"permission": "write"}))
            await c.delete(f"{api}/repos/acme/{repo}/branch_protections/main")
            _ok(await c.post(f"{api}/repos/acme/{repo}/branch_protections", json={
                "rule_name": "main", "enable_push": True, "enable_push_whitelist": True,
                "push_whitelist_usernames": ["gl-admin"], "block_on_outdated_branch": False}))
            log(f"Repository acme/{repo} ready; `main` is protected (only gl-admin can push)")
    data["gitea_url"] = settings.gitea_url
    _save(settings, data)
    if build_image:
        log(f"Building the sandbox image {settings.sandbox_image} (first time: about a minute)...")
        res = await run(["docker", "build", "-q", "-t", settings.sandbox_image, str(ROOT / "sandbox")], env=clean_env(), timeout=900)
        if not res.ok:
            raise RuntimeError(f"sandbox image build failed: {res.out[-500:]}")
        log("Sandbox image ready")
    log(f"Done. Sign in to {settings.gitea_public_url} as gl-admin; the password is in state/sandbox.json")
    return data


def list_scenarios() -> list[str]:
    return sorted(p.parent.name for p in (EXAMPLES / "scenarios").glob("*/scenario.json"))


async def open_scenario(settings: Settings, name: str, log=print) -> str:
    folder = EXAMPLES / "scenarios" / name
    spec = json.loads((folder / "scenario.json").read_text(encoding="utf-8"))
    data = load_sandbox(settings)
    if not data:
        raise RuntimeError("run `greenlight setup` first")
    author = spec.get("author", "alice")
    repo_name = spec["repo"]
    branch = f"{spec['branch']}-{secrets.token_hex(2)}"
    api = settings.gitea_url + "/api/v1"
    tmp = Path(tempfile.mkdtemp(prefix="gl-pr-"))
    try:
        repo = await Repo.clone(f"{settings.gitea_url}/{repo_name}.git", tmp / "repo", author, data["passwords"][author])
        await repo.git("config", "user.name", author.capitalize())
        await repo.git("config", "user.email", f"{author}@acme.test")
        await repo.git("checkout", "-q", "-b", branch)
        files = folder / "files"
        if files.exists():
            shutil.copytree(files, tmp / "repo", dirs_exist_ok=True)
        for rel in spec.get("delete", []):
            (tmp / "repo" / rel).unlink(missing_ok=True)
        await repo.git("add", "-A")
        await repo.git("commit", "-q", "-m", spec.get("commit_message", spec["title"]))
        await repo.git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", timeout=120)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    body = spec.get("body", "")
    if spec.get("body_file"):
        body = (folder / spec["body_file"]).read_text(encoding="utf-8")
    async with httpx.AsyncClient(timeout=30, auth=(author, data["passwords"][author])) as c:
        issue_no = None
        if spec.get("issue"):
            issue = spec["issue"]
            ibody = (folder / issue["body_file"]).read_text(encoding="utf-8") if issue.get("body_file") else issue.get("body", "")
            async with httpx.AsyncClient(timeout=30, auth=("gl-admin", data["passwords"]["gl-admin"])) as ac:
                r = _ok(await ac.post(f"{api}/repos/{repo_name}/issues", json={"title": issue["title"], "body": ibody}))
                issue_no = r.json()["number"]
            body = body.replace("{issue}", str(issue_no))
        r = _ok(await c.post(f"{api}/repos/{repo_name}/pulls", json={"title": spec["title"], "body": body,
                                                                    "head": branch, "base": "main"}))
        pr = r.json()
    if spec.get("ci_comment"):
        text = (folder / spec["ci_comment"]).read_text(encoding="utf-8")
        async with httpx.AsyncClient(timeout=30, auth=("ci-bot", data["passwords"]["ci-bot"])) as c:
            _ok(await c.post(f"{api}/repos/{repo_name}/issues/{pr['number']}/comments", json={"body": text}))
    log(f"Opened {repo_name}#{pr['number']} \"{spec['title']}\" as {author}: {pr['html_url']}")
    return f"{repo_name}#{pr['number']}"

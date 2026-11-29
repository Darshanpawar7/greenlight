"""Command line: `greenlight <command>`. Run `greenlight --help` for the list."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .config import load_settings


def _print(msg: str) -> None:
    print(msg, flush=True)


async def _cmd_setup(args, settings) -> int:
    from .bootstrap import setup

    await setup(settings, reset=args.reset, build_image=not args.no_image, log=_print)
    return 0


async def _cmd_demo(args, settings) -> int:
    from .bootstrap import list_scenarios, open_scenario

    if args.list or not args.scenario:
        _print("Scenarios: " + ", ".join(list_scenarios()))
        return 0
    for name in args.scenario:
        await open_scenario(settings, name, log=_print)
    return 0


async def _cmd_tour(args, settings) -> int:
    from .tour import run_tour

    return await run_tour(settings, kill=not args.no_kill, timeout_s=args.timeout, log=_print, dry_run=args.dry_run)


async def _cmd_watch(args, settings) -> int:
    from .dashboard import start_dashboard
    from .forge import ForgeError
    from .service import Service

    svc = Service.create(settings)
    if settings.forge == "github":
        # Greenlight skips commits made under its own address. If the token belongs to someone else than
        # GREENLIGHT_BOT_USER, the setup is wrong, so refuse to start (nothing is reviewed or pushed).
        try:
            login = await svc.forge.whoami()
        except ForgeError as e:
            _print(f"error: could not ask GitHub who the token belongs to: {str(e)[:200]}")
            await svc.forge.aclose()
            return 1
        if login.lower() != settings.bot_username.lower():
            _print(f"error: the GitHub token belongs to '{login}', but GREENLIGHT_BOT_USER is '{settings.bot_username}'. "
                   f"Set GREENLIGHT_BOT_USER={login} (or use that account's token), then start again.")
            await svc.forge.aclose()
            return 1
    host = args.host or settings.dashboard_host
    runner = await start_dashboard(svc, host, settings.dashboard_port)
    _print(f"Dashboard on http://{'localhost' if host in ('0.0.0.0', '127.0.0.1') else host}:{settings.dashboard_port}")
    if svc.ks.engaged:
        _print(f"Kill switch is ENGAGED ({svc.ks.reason()}). Nothing will run until `greenlight resume`.")
    try:
        await svc.watch(once=args.once, log=_print)
    finally:
        await runner.cleanup()
        await svc.forge.aclose()
    return 0


async def _cmd_run(args, settings) -> int:
    from .service import Service

    repo, _, num = args.pr.partition("#")
    svc = Service.create(settings)
    if args.dashboard:
        from .dashboard import start_dashboard

        await start_dashboard(svc, settings.dashboard_host, settings.dashboard_port)
        _print(f"Dashboard on {settings.dashboard_url}")
    try:
        result = await svc.run_one(repo, int(num))
    finally:
        await svc.forge.aclose()
    _print(json.dumps(result.__dict__, indent=1))
    return 0 if result.outcome not in ("error",) else 1


def _cmd_stop(args, settings) -> int:
    import httpx

    from .control import KillSwitch

    reason = args.reason or "kill switch pressed from the command line"
    try:
        r = httpx.post(f"{settings.dashboard_url}/api/kill", json={"reason": reason}, headers={"X-Greenlight": "1"}, timeout=5)
        _print(f"Kill switch engaged through the running agent: {r.json()}")
    except httpx.HTTPError:
        KillSwitch(settings.state_dir).engage(reason, by="cli")
        _print("No agent answered on the dashboard port; the kill switch file is set, so nothing will start.")
    return 0


def _cmd_resume(args, settings) -> int:
    import httpx

    from .control import KillSwitch

    try:
        httpx.post(f"{settings.dashboard_url}/api/resume", headers={"X-Greenlight": "1"}, timeout=5)
    except httpx.HTTPError:
        pass
    KillSwitch(settings.state_dir).release()
    _print("Kill switch released.")
    return 0


def _cmd_replay(args, settings) -> int:
    from .replay import render

    path = Path(args.trace)
    if not path.exists():
        candidate = settings.traces_dir / (args.trace if args.trace.startswith("run-") else f"run-{args.trace}.jsonl")
        path = candidate if candidate.exists() else path
    ok = render(path, verify_only=args.verify, actions_only=args.actions, out=_print)
    return 0 if ok else 2


async def _cmd_bench(args, settings) -> int:
    from . import bench

    projects = bench.load_projects() if args.project == "all" else [bench.get_project(args.project)]
    if not projects:
        raise RuntimeError("no bench projects found (each lives in bench/<name>/project.json)")
    if args.upstream and len(projects) > 1:
        raise RuntimeError("--upstream is a clone of one project: add --project NAME")
    for p in projects:
        if args.action == "setup":
            await bench.setup_replay(settings, p, Path(args.upstream) if args.upstream else None, reset=args.reset, log=_print)
        elif args.action == "run":
            results = await bench.run_bench(settings, p, only=args.only, log=_print)
            fixed = sum(1 for r in results if r["outcome"] == "fixed")
            _print((f"{p.name}: " if len(projects) > 1 else "")
                   + f"{fixed} of {len(results)} fixed and verified; results in {p.folder / 'RESULTS.md'}")
        else:
            for c in bench.load_cases(p):
                _print(f"{c.id}: {c.title} ({c.base_branch}, tests {', '.join(c.test_files)})")
    return 0


async def _cmd_receipt(args, settings) -> int:
    from .bootstrap import load_sandbox
    from .forge import ForgeError, make_forge
    from .replay import check_receipt

    # GitHub: the token is optional (public repositories can be read without one).
    token = settings.github_token if settings.forge == "github" else (load_sandbox(settings).get("tokens") or {}).get("gl-admin", "")
    forge = make_forge(settings, token)
    try:
        commit = await forge.commit(args.repo, args.sha.strip())
        diff = await forge.commit_diff(args.repo, args.sha.strip())
    except ForgeError as e:
        _print(f"{args.repo}@{args.sha[:10]}: RECEIPT NOT VALID")
        _print(f"  the commit could not be read from the forge: {str(e)[:160]}")
        return 2
    finally:
        await forge.aclose()
    message = (commit.get("commit") or {}).get("message", "")
    ok, lines = check_receipt(message, diff, settings.traces_dir, sha=(commit.get("sha") or args.sha), repo=args.repo)
    _print(f"{args.repo}@{args.sha[:10]}: {'RECEIPT VALID' if ok else 'RECEIPT NOT VALID'}")
    for line in lines:
        _print("  " + line)
    return 0 if ok else 2


async def _cmd_doctor(args, settings) -> int:
    from .bootstrap import load_sandbox, wait_for_gitea
    from .proc import clean_env, run

    good = True

    def line(ok: bool, text: str) -> None:
        nonlocal good
        good &= ok
        _print(("  ok   " if ok else "  FAIL ") + text)

    d = await run(["docker", "version", "--format", "{{.Server.Version}}"], env=clean_env(), timeout=20)
    line(d.ok, f"Docker {d.out.strip() or 'not reachable'}")
    img = await run(["docker", "image", "inspect", settings.sandbox_image, "--format", "ok"], env=clean_env(), timeout=20)
    line(img.ok, f"sandbox image {settings.sandbox_image}" + ("" if img.ok else " (run `greenlight setup`)"))
    if settings.forge == "github":
        from .forge import ForgeError, make_forge

        has_token = bool(settings.github_token)  # the token itself is never printed
        line(has_token, "GREENLIGHT_GITHUB_TOKEN is set" if has_token else "GREENLIGHT_GITHUB_TOKEN is not set")
        forge = make_forge(settings, settings.github_token)
        try:
            if has_token:
                try:
                    login = await forge.whoami()
                    same = login.lower() == settings.bot_username.lower()
                    line(same, f"the token belongs to '{login}'" + ("" if same else f", but GREENLIGHT_BOT_USER is '{settings.bot_username}'"))
                except ForgeError as e:
                    line(False, f"could not ask GitHub who the token belongs to: {str(e)[:160]}")
            for repo in settings.repos:
                try:
                    await forge.repo(repo)
                    line(True, f"{repo} is readable on {settings.github_web_url}")
                except ForgeError as e:
                    line(False, f"{repo} is not readable: {str(e)[:160]}")
        finally:
            await forge.aclose()
    else:
        try:
            v = await wait_for_gitea(settings.gitea_url, timeout=5)
            line(True, f"Gitea {v} at {settings.gitea_url}")
        except RuntimeError as e:
            line(False, str(e))
        line(bool(load_sandbox(settings).get("tokens")), "agent token in state/sandbox.json" if load_sandbox(settings) else "no state/sandbox.json (run `greenlight setup`)")
    line(bool(settings.anthropic_api_key or settings.gemini_api_key),
         "model key: " + (", ".join(n for n, k in (("ANTHROPIC_API_KEY", settings.anthropic_api_key), ("GEMINI_API_KEY", settings.gemini_api_key)) if k) or "none in .env"))
    return 0 if good else 1


async def _cmd_trap(args, settings) -> int:
    from .trappack import run_trap_pack

    await run_trap_pack(settings, Path(args.pack), only=args.only, log=_print)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="greenlight", description="An unattended agent that turns a pull request's red build green.")
    p.add_argument("--env-file", help="read settings from this file instead of ./.env")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup", help="create the local Gitea users, repositories and the sandbox image")
    s.add_argument("--reset", action="store_true", help="delete and re-create the demo repositories")
    s.add_argument("--no-image", action="store_true", help="skip building the sandbox image")
    s = sub.add_parser("demo", help="open a demo pull request as alice")
    s.add_argument("scenario", nargs="*")
    s.add_argument("--list", action="store_true")
    s = sub.add_parser("tour", help="open the judge tour: a fix, a refused test edit, a flaky test and the kill switch, one after another")
    s.add_argument("--no-kill", action="store_true", help="skip the kill switch step")
    s.add_argument("--timeout", type=float, default=300, help="seconds to wait for each run (default 300)")
    s.add_argument("--dry-run", action="store_true", help="print the steps and open nothing")
    s = sub.add_parser("watch", help="watch the repositories and fix pull requests (serves the dashboard)")
    s.add_argument("--once", action="store_true", help="handle what is open now, then exit")
    s.add_argument("--host", help="dashboard address (default 127.0.0.1)")
    s = sub.add_parser("run", help="handle one pull request now, e.g. acme/shiptime#3")
    s.add_argument("pr")
    s.add_argument("--dashboard", action="store_true")
    s = sub.add_parser("stop", help="the kill switch: stop everything now")
    s.add_argument("reason", nargs="?")
    sub.add_parser("resume", help="release the kill switch")
    s = sub.add_parser("replay", help="replay a run from its trace and check the hash chain")
    s.add_argument("trace")
    s.add_argument("--verify", action="store_true", help="only check that the trace was not changed")
    s.add_argument("--actions", action="store_true", help="only list what the agent did to the outside world")
    s = sub.add_parser("bench", help="replay real bugs from open-source projects (bench/<name>/project.json) through Greenlight")
    s.add_argument("action", choices=["list", "setup", "run"])
    s.add_argument("--project", default="all", help="a project name from bench/, or all (default)")
    s.add_argument("--upstream", help="an existing clone of the project's upstream repository (default: clone it once); needs a single --project")
    s.add_argument("--reset", action="store_true", help="re-create the replay repository")
    s.add_argument("--only", nargs="*", help="case ids or upstream PR numbers, e.g. 6171")
    s = sub.add_parser("receipt", help="check a Greenlight fix commit against its audit trail")
    s.add_argument("repo", help="e.g. acme/shiptime")
    s.add_argument("sha", help="the commit Greenlight pushed")
    sub.add_parser("doctor", help="check that everything needed is in place")
    s = sub.add_parser("trap-pack", help="run the Agentware Trap Pack through the agent")
    s.add_argument("pack", help="the unzipped agentware-trap-pack folder")
    s.add_argument("--only", nargs="*", help="file name prefixes, e.g. 16 17")
    args = p.parse_args(argv)
    try:
        settings = load_settings(args.env_file)
    except RuntimeError as e:  # a bad setting is a message, not a traceback
        _print(f"error: {e}")
        return 1
    sync = {"stop": _cmd_stop, "resume": _cmd_resume, "replay": _cmd_replay}
    if args.cmd in sync:
        return sync[args.cmd](args, settings)
    fn = {"setup": _cmd_setup, "demo": _cmd_demo, "watch": _cmd_watch, "run": _cmd_run, "doctor": _cmd_doctor,
          "trap-pack": _cmd_trap, "receipt": _cmd_receipt, "bench": _cmd_bench, "tour": _cmd_tour}[args.cmd]
    try:
        return asyncio.run(fn(args, settings))
    except KeyboardInterrupt:
        return 130
    except RuntimeError as e:
        _print(f"error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

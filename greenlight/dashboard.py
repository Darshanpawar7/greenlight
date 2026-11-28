"""Live monitoring: a local web dashboard fed by the audit trail.

GET  /                 the dashboard page
GET  /api/state        watcher status, spend, recent runs
GET  /api/runs/{id}    every trace record of one run (read from its JSONL file)
GET  /api/stream       live records (server-sent events)
POST /api/kill         the kill switch: stops the current run at once and latches
POST /api/resume       releases the kill switch

Write calls need the `X-Greenlight: 1` header, which a cross-site page cannot
send without a CORS preflight this server never approves.
"""

from __future__ import annotations

import asyncio
import json
import re
from importlib import resources
from pathlib import Path

from aiohttp import web

from .service import Service
from .trace import read_trace, verify_chain

RUN_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$")


def _static(name: str) -> str:
    return resources.files("greenlight").joinpath("static", name).read_text(encoding="utf-8")


def make_app(svc: Service) -> web.Application:
    app = web.Application()

    async def index(_req: web.Request) -> web.Response:
        return web.Response(text=_static("index.html"), content_type="text/html",
                            headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                     "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                                                                "font-src https://fonts.gstatic.com; script-src 'self' 'unsafe-inline'; connect-src 'self'"})

    async def state(_req: web.Request) -> web.Response:
        return web.json_response(svc.snapshot())

    async def run_detail(req: web.Request) -> web.Response:
        run_id = req.match_info["run_id"]
        if not RUN_ID_RE.match(run_id):
            raise web.HTTPBadRequest(text="bad run id")
        path: Path = svc.settings.traces_dir / f"run-{run_id}.jsonl"
        if not path.exists():
            raise web.HTTPNotFound(text="no such run")
        records = read_trace(path)
        ok, msg = verify_chain(records)
        return web.json_response({"run_id": run_id, "records": records, "chain_ok": ok, "chain": msg})

    async def stream(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(req)
        q = svc.bus.subscribe()
        try:
            await resp.write(f"data: {json.dumps({'kind': 'service', 'data': svc.snapshot()})}\n\n".encode())
            while True:
                try:
                    rec = await asyncio.wait_for(q.get(), timeout=15)
                    await resp.write(f"data: {json.dumps(rec, default=str)}\n\n".encode())
                except asyncio.TimeoutError:
                    await resp.write(b": keep-alive\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            svc.bus.unsubscribe(q)
        return resp

    def _guard(req: web.Request) -> None:
        if req.headers.get("X-Greenlight") != "1":
            raise web.HTTPForbidden(text="missing X-Greenlight header")

    async def kill(req: web.Request) -> web.Response:
        _guard(req)
        body = await req.json() if req.can_read_body else {}
        reason = str(body.get("reason") or "kill switch pressed on the dashboard")[:200]
        n = svc.ks.engage(reason, by="dashboard")
        svc.bus.publish({"kind": "killswitch", "data": {"engaged": True, "reason": reason, "cancelled_tasks": n,
                                                       "run_id": svc.current_run}})
        svc.publish_status()
        return web.json_response({"engaged": True, "cancelled_tasks": n})

    async def resume(req: web.Request) -> web.Response:
        _guard(req)
        svc.ks.release()
        svc.bus.publish({"kind": "killswitch", "data": {"engaged": False}})
        svc.publish_status()
        return web.json_response({"engaged": False})

    app.router.add_get("/", index)
    app.router.add_get("/api/state", state)
    app.router.add_get("/api/runs/{run_id}", run_detail)
    app.router.add_get("/api/stream", stream)
    app.router.add_post("/api/kill", kill)
    app.router.add_post("/api/resume", resume)
    return app


async def start_dashboard(svc: Service, host: str, port: int) -> web.AppRunner:
    runner = web.AppRunner(make_app(svc), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    return runner

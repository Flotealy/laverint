"""FastAPI app exposing every laundry room's live state on a single page.

Two properties matter once more than a handful of people open the page:

* **Upstream traffic is independent of the audience.** Only ``LaundryHub`` ever
  calls TouchNPai, on its own schedule, whether zero or a thousand people are
  watching. Nothing in a request path reaches the API.
* **Each viewer receives only what changed.** Renders are shared between viewers
  with the same filters, and a connection stays silent when its own view is
  unchanged.
"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, Tuple

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import views
from .hub import LaundryHub

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"

#: How long a connection waits before emitting a keep-alive comment.
IDLE_PING = 25.0

hub = LaundryHub()
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))


@asynccontextmanager
async def lifespan(app: FastAPI):
    # The poller starts with the process, not with the first visitor, and keeps
    # running after the last one leaves.
    await hub.start()
    try:
        yield
    finally:
        await hub.stop()


app = FastAPI(title="LaverINT", docs_url="/api/docs", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# --------------------------------------------------------------- rendering ---

#: Rendered payloads shared by every connection, keyed by filter combination.
#: There are only 6 building choices x 2 "free" states, so a crowd costs at most
#: 12 renders per version instead of one render per viewer.
_payloads: Dict[Tuple[str, bool], Tuple[str, int]] = {}
_payload_version = -1


def _filters(building: Optional[str], free: Optional[str]) -> Tuple[str, bool]:
    """Read the CLI-equivalent selectors off the query string."""
    return (
        views.normalize_building(building, hub),
        free in ("1", "true", "on", "yes"),
    )


def _context(building: str, free_only: bool) -> dict:
    view = views.build_view(hub, building, free_only)
    return {
        "view": view,
        "tabs": views.build_tabs(hub, building, free_only),
        "filters": view["filters"],
    }


def payload_for(building: str, free_only: bool) -> Tuple[str, int]:
    """Rendered fragments for one filter combination, plus a change token.

    Cached against ``hub.version``, which the hub bumps on every refresh and on
    its re-render tick. Everything runs on the event loop, so no lock is needed
    and concurrent viewers of the same filters share a single render.
    """
    global _payload_version
    if hub.version != _payload_version:
        _payloads.clear()
        _payload_version = hub.version

    key = (building, free_only)
    cached = _payloads.get(key)
    if cached is None:
        context = _context(building, free_only)
        body = json.dumps(
            {
                "tabs": templates.get_template("_tabs.html").render(**context),
                "view": templates.get_template("_view.html").render(**context),
            }
        )
        # Hashed once per (version, filters); compared per viewer in O(1).
        cached = (body, hash(body))
        _payloads[key] = cached
    return cached


# ------------------------------------------------------------------ routes ---


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index(
    request: Request,
    building: Optional[str] = Query(None),
    free: Optional[str] = Query(None),
) -> HTMLResponse:
    """The page, fully rendered. Works without JavaScript."""
    code, free_only = _filters(building, free)
    context = _context(code, free_only)
    context["generated_at"] = datetime.now().strftime("%H:%M:%S")
    return templates.TemplateResponse(request, "index.html", context)


@app.get("/manifest.webmanifest", include_in_schema=False)
async def manifest() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json"
    )


@app.get("/api/stream", include_in_schema=False)
async def stream(
    request: Request,
    building: Optional[str] = Query(None),
    free: Optional[str] = Query(None),
) -> StreamingResponse:
    """Server-sent events carrying **rendered HTML** for this client's filters.

    The hub only signals that its state moved; this connection then renders (or
    reuses) the fragments for its own filters, and sends them only if they
    differ from what this viewer already has.
    """
    code, free_only = _filters(building, free)
    separator = "\n\n"

    async def events():
        with hub.subscribe() as queue:
            body, last = payload_for(code, free_only)
            yield f"data: {body}{separator}"

            while True:
                if await request.is_disconnected():
                    break
                try:
                    await asyncio.wait_for(queue.get(), timeout=IDLE_PING)
                except asyncio.TimeoutError:
                    # Comment frame: keeps proxies from closing an idle stream.
                    yield f": keep-alive{separator}"
                    continue

                body, token = payload_for(code, free_only)
                if token == last:
                    # Nothing this viewer would see has changed - a machine
                    # freed up in a building they filtered out, or only the
                    # clock moved. Stay silent rather than resend the page.
                    continue
                last = token
                yield f"data: {body}{separator}"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/state")
async def state() -> JSONResponse:
    """Current snapshot of every building, served from cache.

    Includes the rendered labels (``detail``, ``elapsed_label``, ``headline``)
    so an API consumer gets the same wording as the page and the CLI.
    """
    return JSONResponse(hub.snapshot())


@app.get("/api/buildings/{building}")
async def building_state(building: str) -> JSONResponse:
    """Single building, for clients that only care about one laundry room."""
    key = building.upper()
    if key not in hub.states:
        return JSONResponse({"detail": f"Bâtiment inconnu : {building}"}, status_code=404)
    return JSONResponse(hub.states[key].payload())


@app.get("/api/health", include_in_schema=False)
async def health() -> JSONResponse:
    snap = hub.snapshot()
    return JSONResponse(
        {
            "healthy": snap["healthy"],
            "throttled": snap["throttled"],
            "version": snap["version"],
            # Upstream request rate does not depend on these two numbers.
            "viewers": hub.subscriber_count,
            "rendered_variants": len(_payloads),
            "upstream_requests": hub.upstream_requests,
        }
    )

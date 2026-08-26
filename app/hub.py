"""Background poller keeping a shared, always-servable snapshot of every laundry.

The TouchNPai throttler is **global, not per-client**: its counters are shared by
everyone using the API. Measured on a live window, ``x-ratelimit-remaining-short``
drained from 21 to 1 in 33s while this process issued only three requests -- the
rest was other people's traffic. When the bucket empties, every caller is blocked
for up to ~55s, then it refills and the cycle repeats.

Two consequences drive the design:

* No polling interval makes 429s avoidable. Being blocked is a normal, recurring
  state caused by aggregate load, so the cache must always be servable.
* A block counts down in real time and is **not** extended by requests made while
  it is active (observed: 52s -> 42s -> 32s across probes 10s apart). So the
  correct response is to wait exactly what ``retry-after-short`` announces and
  then resume promptly -- an escalating backoff would only miss open windows.

Since the budget is shared, the sweep is also deliberately frugal: one burst of
five requests per cycle, rather than a steady dribble.
"""

import asyncio
import contextlib
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from laverint import ENDPOINTS, AsyncLaverint, Machine

from . import render

log = logging.getLogger("laverie.hub")

#: Seconds between the five requests of one sweep. Kept short so the whole sweep
#: lands inside a single open window and yields one coherent snapshot; spreading
#: it out would cost the same five shared credits while risking a block midway.
REQUEST_SPACING = float(os.getenv("LAVERIE_REQUEST_SPACING", "1.5"))
#: Delay between two sweeps: one refresh per minute. That is 5 of the ~25
#: requests the shared window allows, so the app stays a modest share of a
#: budget it does not own.
CYCLE_INTERVAL = float(os.getenv("LAVERIE_CYCLE_INTERVAL", "60"))
#: Fallback pause when the API returns 429 without a usable hint.
DEFAULT_BACKOFF = 55.0
#: Small cushion over the announced delay, to absorb clock skew only. The block
#: is not extended by requests made during it, so there is nothing to escalate.
BACKOFF_PADDING = 3.0
MAX_BACKOFF = 120.0
#: A building whose last successful fetch is older than this is flagged stale.
STALE_AFTER = 180.0
#: How often subscribers are nudged to re-render even without new API data.
#: ``Machine.elapsed`` is derived from the clock, so a re-render alone keeps
#: "occupée (depuis 14 min)" advancing between two sweeps -- no request needed.
TICK_INTERVAL = 20.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _machine_payload(m: Machine) -> Dict[str, Any]:
    """Serialise a Machine for the JSON API.

    Carries both the raw values and the strings the page displays, so an API
    consumer never has to re-implement the wording of ``laverint.cli``.
    """
    return {
        "id": m.id,
        "building": m.building,
        "number": m.number,
        "name": render.machine_name(m),
        "type": m.type,
        "kind": render.machine_kind(m),
        "running": m.running,
        "available": m.available,
        "price": m.price,
        "price_label": render.format_price(m),
        "started_at": m.started_at.isoformat() if m.started_at else None,
        "elapsed_seconds": int(m.elapsed.total_seconds()) if m.elapsed else None,
        "elapsed_label": render.format_elapsed(m),
        "detail": render.machine_detail(m),
        "state_label": render.machine_state_label(m),
        "in_service": bool(m.raw.get("machine_in_service", False)),
    }


@dataclass
class BuildingState:
    """Last known state of one building's laundry room."""

    building: str
    machines: List[Machine] = field(default_factory=list)
    fetched_at: Optional[datetime] = None
    error: Optional[str] = None
    #: True while the poller is waiting out a rate-limit block.
    throttled: bool = False

    @property
    def age(self) -> Optional[float]:
        if self.fetched_at is None:
            return None
        return (_now() - self.fetched_at).total_seconds()

    @property
    def status(self) -> str:
        """One of ``loading``, ``ok``, ``stale`` or ``error``."""
        if self.fetched_at is None:
            return "error" if self.error else "loading"
        if self.error or (self.age or 0) > STALE_AFTER:
            return "stale"
        return "ok"

    def payload(self) -> Dict[str, Any]:
        machines = render.sort_machines(self.machines)
        washers = [m for m in machines if m.type == "washer"]
        return {
            "building": self.building,
            "machines": [_machine_payload(m) for m in machines],
            # Only claim a count once there is one; see views._building_view.
            "headline": (
                render.building_headline(self.building, machines)
                if self.fetched_at is not None
                else f"Laverie {self.building}"
            ),
            "total": len(machines),
            "free": sum(1 for m in machines if m.available),
            "running": sum(1 for m in machines if m.running),
            "washers_total": len(washers),
            "washers_free": sum(1 for m in washers if m.available),
            "status": self.status,
            "error": self.error,
            "throttled": self.throttled,
            "fetched_at": self.fetched_at.isoformat() if self.fetched_at else None,
            "age_seconds": int(self.age) if self.age is not None else None,
            "age_label": render.format_age(self.age),
        }


class LaundryHub:
    """Polls every building in a loop and broadcasts snapshots to subscribers."""

    def __init__(self) -> None:
        self.buildings: List[str] = list(ENDPOINTS)
        self.states: Dict[str, BuildingState] = {
            b: BuildingState(building=b) for b in self.buildings
        }
        self.version = 0
        self._client: Optional[AsyncLaverint] = None
        self._task: Optional[asyncio.Task] = None
        self._ticker: Optional[asyncio.Task] = None
        self._subscribers: set = set()
        self._backoff_until = 0.0
        #: Consecutive 429s; reset by the first request that gets through.
        self._consecutive_429 = 0
        #: Total upstream calls since boot. Should track the sweep schedule and
        #: nothing else -- if it grows with traffic, something in a request path
        #: is reaching the API.
        self.upstream_requests = 0

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        self._client = AsyncLaverint(timeout=10.0)
        self._task = asyncio.create_task(self._run(), name="laundry-poller")
        self._ticker = asyncio.create_task(self._tick(), name="laundry-ticker")

    async def stop(self) -> None:
        for task in (self._task, self._ticker):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self._client:
            await self._client.aclose()

    async def _tick(self) -> None:
        """Re-render on a timer so elapsed labels stay accurate to the minute."""
        while True:
            await asyncio.sleep(TICK_INTERVAL)
            self._broadcast()

    # -- polling -----------------------------------------------------------

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                started = loop.time()
                for building in self.buildings:
                    await self._respect_backoff()
                    await self._fetch(building)
                    await asyncio.sleep(REQUEST_SPACING)
                # Keep a steady sweep period regardless of how long it took.
                await asyncio.sleep(max(0.0, CYCLE_INTERVAL - (loop.time() - started)))
            except asyncio.CancelledError:
                raise
            except Exception:  # never let the poller die
                log.exception("poller iteration failed")
                await asyncio.sleep(REQUEST_SPACING)

    async def _respect_backoff(self) -> None:
        remaining = self._backoff_until - asyncio.get_running_loop().time()
        if remaining > 0:
            await asyncio.sleep(remaining)

    @property
    def subscriber_count(self) -> int:
        """Connected viewers. Deliberately has no effect on polling."""
        return len(self._subscribers)

    async def _fetch(self, building: str) -> None:
        state = self.states[building]
        assert self._client is not None
        self.upstream_requests += 1
        try:
            machines = await self._client.get_machines(building)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                self._enter_backoff(exc.response)
                state.throttled = True
                state.error = "API saturée, données en cache"
            else:
                state.error = f"HTTP {exc.response.status_code}"
            log.warning("%s: %s", building, state.error)
        except httpx.HTTPError as exc:
            state.error = f"Réseau indisponible ({type(exc).__name__})"
            log.warning("%s: %s", building, state.error)
        else:
            state.machines = machines
            state.fetched_at = _now()
            state.error = None
            state.throttled = False
            self._consecutive_429 = 0
        self._broadcast()

    def _enter_backoff(self, response: httpx.Response) -> None:
        """Pause every upstream call until the announced block expires.

        ``retry-after-short`` is an accurate countdown of a block that ticks down
        on its own, so it is followed literally plus a small cushion. Waiting any
        longer just means sitting out part of the next open window.
        """
        hint = response.headers.get("retry-after-short") or response.headers.get(
            "retry-after"
        )
        try:
            wait = float(hint) if hint else DEFAULT_BACKOFF
        except ValueError:
            wait = DEFAULT_BACKOFF

        self._consecutive_429 += 1
        wait = min(max(wait + BACKOFF_PADDING, 5.0), MAX_BACKOFF)

        self._backoff_until = asyncio.get_running_loop().time() + wait
        log.info(
            "blocked (%d in a row), waiting %.0fs for the window to reopen",
            self._consecutive_429,
            wait,
        )

    # -- snapshots & fan-out ----------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        buildings = [
            self.states[b].payload() for b in self.buildings
        ]
        machines = [m for b in buildings for m in b["machines"]]
        ready = [b for b in buildings if b["status"] in ("ok", "stale")]
        return {
            "version": self.version,
            "generated_at": _now().isoformat(),
            "buildings": buildings,
            "totals": {
                "free": sum(1 for m in machines if m["available"]),
                "running": sum(1 for m in machines if m["running"]),
                "total": len(machines),
            },
            "healthy": len(ready) == len(buildings),
            "throttled": any(b["throttled"] for b in buildings),
            "refresh_seconds": int(CYCLE_INTERVAL),
        }

    def _broadcast(self) -> None:
        """Signal subscribers that the state is worth re-rendering.

        Only a version number travels: rendering happens per connection, since
        each one carries its own building/free filters.
        """
        self.version += 1
        for queue in list(self._subscribers):
            # Drop the pending item rather than block: subscribers only ever
            # care about the latest version.
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(self.version)

    @contextlib.contextmanager
    def subscribe(self):
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

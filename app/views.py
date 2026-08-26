"""Turns hub state + filters into finished text for the templates.

This is the only place that decides what a user reads. The browser receives
rendered HTML and never formats a duration, a count or a price itself.
"""

from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from . import render
from .hub import CYCLE_INTERVAL, LaundryHub


def normalize_building(value: Optional[str], hub: LaundryHub) -> str:
    """Validate the building selector, falling back to "every laundry"."""
    if not value:
        return render.ALL
    key = value.upper()
    return key if key in hub.states else render.ALL


def query(building: str, free_only: bool) -> str:
    """Canonical query string for a filter combination."""
    params = {}
    if building != render.ALL:
        params["building"] = building
    if free_only:
        params["free"] = "1"
    return ("?" + urlencode(params)) if params else "/"


def _building_view(
    hub: LaundryHub, code: str, free_only: bool
) -> Dict[str, Any]:
    state = hub.states[code]
    status = state.status
    machines = render.sort_machines(state.machines)
    shown = render.select(machines, free_only)
    free = sum(1 for m in machines if m.available)

    # A laundry that has never answered is simply still loading; one that has
    # answered before shows its last known numbers. Either way the page never
    # mentions the API's throttling -- the "Mis a jour" line says all a reader
    # needs to judge how fresh this is.
    has_data = state.fetched_at is not None
    if not has_data:
        status = "loading"
    elif status == "stale":
        status = "ok"

    # The only thing worth flagging beyond the headline is a full laundry.
    badge = "Complet" if has_data and free == 0 else None

    freshness = (
        f"Mis à jour {render.format_age(state.age)}"
        if has_data
        else "Interrogation en cours…"
    )

    washers = sum(1 for m in machines if m.type == "washer")
    subtitle = f"{washers} lave-linge" if has_data else ""

    return {
        "building": code,
        # Same sentence as laverint.cli._print_building - but only once there is
        # something to count. "0/0 machine(s) libre(s)" would state a fact we do
        # not have yet.
        "headline": (
            render.building_headline(code, machines) if has_data else f"Laverie {code}"
        ),
        "subtitle": subtitle,
        "badge": badge,

        "status": status,
        "empty_note": "Aucune machine libre ici." if free_only else "Aucune machine signalée.",
        "freshness": freshness,
        "machines": [
            {
                "name": render.machine_name(m),
                "type": m.type,
                "kind": render.machine_kind(m),
                "running": m.running,
                "state_label": render.machine_state_label(m),
                # "depuis 14 min" — the parenthetical of cli._print_machine,
                # without repeating the state already shown above it.
                "timer": f"depuis {render.format_elapsed(m)}" if m.running else "",
                "detail": render.machine_detail(m),
                "price_label": render.format_price(m),
            }
            for m in shown
        ],
    }


def build_tabs(hub: LaundryHub, building: str, free_only: bool) -> List[Dict[str, Any]]:
    total_free = sum(
        1 for s in hub.states.values() for m in s.machines if m.available
    )
    tabs = [
        {
            "key": render.ALL,
            "label": "Tout",
            "count": total_free,
            "loading": False,
            "selected": building == render.ALL,
            "href": query(render.ALL, free_only),
        }
    ]
    for code, state in hub.states.items():
        tabs.append(
            {
                "key": code,
                "label": code,
                "count": sum(1 for m in state.machines if m.available),
                "loading": state.status == "loading",
                "selected": building == code,
                "href": query(code, free_only),
            }
        )
    return tabs


def build_view(hub: LaundryHub, building: str, free_only: bool) -> Dict[str, Any]:
    codes = list(hub.states) if building == render.ALL else [building]
    buildings = [_building_view(hub, c, free_only) for c in codes]

    every = [m for c in codes for m in hub.states[c].machines]
    reachable = sum(1 for c in codes if hub.states[c].fetched_at is not None)
    ages = [hub.states[c].age for c in codes if hub.states[c].age is not None]

    unsettled = any(b["status"] not in ("ok", "stale") for b in buildings)
    nothing = not any(b["machines"] for b in buildings)

    return {
        "buildings": buildings,
        "totals": {
            "free": sum(1 for m in every if m.available),
            "running": sum(1 for m in every if m.running),
            "total": len(every),
            "reachable": reachable,
            "buildings": len(codes),
            # Worst case across the shown laundries, so the headline figure is
            # never more optimistic than the oldest card under it.
            "age": render.format_age(max(ages)) if ages else "—",
        },
        # Only when every reachable laundry genuinely has nothing to show; the
        # notice already covers loading and unreachable buildings.
        "empty_message": (
            "Aucune machine ne correspond au filtre."
            if nothing and not unsettled
            else None
        ),
        "filters": {
            "building": building,
            "free_only": free_only,
            "toggle_free_href": query(building, not free_only),
            "self_href": query(building, free_only),
        },
        "refresh_seconds": int(CYCLE_INTERVAL),
    }

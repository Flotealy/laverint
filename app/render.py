"""Presentation layer, mirroring the formatting rules of ``laverint.cli``.

The library's CLI is the reference for how a laundry reads in French. These
helpers reuse its exact wording and elapsed-time format so that ``laverint U3``
and the web page never phrase the same state differently.

Everything here runs server-side: the browser receives finished text, never the
raw numbers to format itself.
"""

from typing import Iterable, List, Optional

from laverint import Machine

#: Building selector meaning "every laundry", the CLI's ``--all``.
ALL = "ALL"


def format_elapsed(machine: Machine) -> str:
    """Elapsed cycle time, e.g. ``"14 min"`` or ``"1h04"``.

    Same rule as ``laverint.cli._format_elapsed``. ``Machine.elapsed`` is
    recomputed from the clock on every access, so calling this again yields a
    fresher label without re-querying the API.
    """
    elapsed = machine.elapsed
    if elapsed is None:
        return ""
    total_minutes = int(elapsed.total_seconds() // 60)
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours}h{minutes:02d}" if hours else f"{minutes} min"


def machine_detail(machine: Machine) -> str:
    """State sentence, e.g. ``"libre"`` or ``"occupée (depuis 14 min)"``.

    Wording taken from ``laverint.cli._print_machine``.
    """
    if machine.running:
        return f"occupée (depuis {format_elapsed(machine)})"
    return "libre"


def machine_state_label(machine: Machine) -> str:
    """Short badge text for the tile heading: ``"Libre"`` / ``"Occupée"``."""
    return "Occupée" if machine.running else "Libre"


def machine_name(machine: Machine) -> str:
    """Display name. The API mixes ``"MACHINE 2"`` and ``"Machine 3"``."""
    name = machine.name.strip()
    if not name:
        return f"Machine {machine.number}"
    return name.title() if name.isupper() else name


def machine_kind(machine: Machine) -> str:
    return "Lave-linge"


def format_price(machine: Machine) -> str:
    return f"{machine.price:.2f}".replace(".", ",") + " €"


def building_headline(building: str, machines: Iterable[Machine]) -> str:
    """Card heading, e.g. ``"U3 — 2/3 machine(s) libre(s)"``.

    Wording taken from ``laverint.cli._print_building``.
    """
    machines = list(machines)
    free = sum(1 for m in machines if m.available)
    return f"{building} — {free}/{len(machines)} machine(s) libre(s)"


def format_age(seconds: Optional[float]) -> str:
    """How long ago a building's numbers were confirmed.

    Deliberately coarse. A to-the-second label would change on every re-render,
    which would defeat the "only send what changed" check on the event stream
    and push the whole page to every viewer several times a minute -- for a
    number nobody reads that precisely.
    """
    if seconds is None:
        return ""
    if seconds < 90:
        return "à l'instant"
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    return f"il y a {hours}h{minutes:02d}" if hours else f"il y a {minutes} min"


def sort_machines(machines: Iterable[Machine]) -> List[Machine]:
    """Washers first, then by machine number, tolerating non-numeric numbers."""

    def key(m: Machine):
        number = (0, int(m.number)) if m.number.isdigit() else (1, 0)
        return (m.type, number)

    return sorted(machines, key=key)


def select(machines: Iterable[Machine], free_only: bool) -> List[Machine]:
    """Apply the CLI's ``--free`` filter."""
    machines = sort_machines(machines)
    return [m for m in machines if m.available] if free_only else machines

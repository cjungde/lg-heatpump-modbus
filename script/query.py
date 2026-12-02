#!/usr/bin/env python3

"""Query an LG heat pump over Modbus and print every value.

Connects over Modbus TCP (a network gateway) or a serial/USB port, reads the
whole heat pump once, and dumps every sub-system's values to the terminal.
Handy for checking a real installation without any application around it.

The library itself only needs the connection protocol; this script selects a
concrete backend, so install the ``cli`` extra first::

    pip install "lg-heatpump-modbus[cli]"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime
from getpass import getuser
from hashlib import pbkdf2_hmac
from pathlib import Path

from modbus_connection import ModbusError
from modbus_connection.cli_helper import (
    CountingUnit,
    add_connection_args,
    connect_from_args,
    print_component,
)

from lg_heatpump_modbus import LIMIT_DATAPOINTS, MODELS, LgHeatPump

# (label, attribute name on LgHeatPump) — the order sections are printed in.
SECTIONS: list[tuple[str, str]] = [
    ("Device", "info"),
    ("Measurements", "sensors"),
    ("Status", "states"),
    ("Settings", "controls"),
    ("Switches", "switches"),
]

DEFAULT_UNIT_ID = 1


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the connection arguments plus the unit id and model."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_connection_args(parser)
    # The unit id is not part of connecting — it varies per device and per tool
    # — so it is added alongside the connection arguments rather than by them.
    parser.add_argument(
        "--unit",
        type=int,
        default=DEFAULT_UNIT_ID,
        help=f"Modbus unit/station address (default: {DEFAULT_UNIT_ID})",
    )
    parser.add_argument(
        "--model",
        choices=sorted(MODELS),
        default="therma_v",
        help="Device model deciding which datapoints are read (default: therma_v)",
    )
    parser.add_argument(
        "--json-dir",
        type=Path,
        default=None,
        help="Directory for one JSON snapshot per query; omit to disable dumping.",
    )
    parser.add_argument(
        "--reprobe-limits",
        action="store_true",
        help=(
            "Ask the unit again which optional limits (power and modulation) it serves."
            " The answer is remembered after the first run, because a unit that does not"
            " serve a limit leaves it unanswered and each one costs a request timeout."
        ),
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help=(
            "Show raw sentinel values (e.g. solar_collector_temperature's 300 °C"
            " no-sensor reading) instead of masking them to None."
        ),
    )
    return parser.parse_args(argv)


def _print(pump: LgHeatPump) -> None:
    """Print every sub-system of the heat pump."""
    for label, attribute in SECTIONS:
        print()
        print_component(getattr(pump, attribute), title=label)


def _print_derived(pump: LgHeatPump) -> None:
    """Print the values the library derives from several registers."""
    print()
    print("Derived")
    print(f"  compressor speed                    {_fmt(pump.sensors.compressor_speed)} rpm")
    print(
        "  water outlet temperature circuit 1  "
        f"{_fmt(pump.water_outlet_temperature_circuit_1)} °C"
    )
    print(
        "  water temperature spread            "
        f"{_fmt(pump.sensors.water_temperature_difference)} K"
    )
    print(
        "  temperature drop circuit 2          "
        f"{_fmt(pump.sensors.water_temperature_drop_circuit_2)} K"
    )
    print(f"  water flow rate                     {_fmt(pump.water_flow_rate)} l/min")
    print(f"  backup heater steps                 {_fmt(pump.states.backup_heater_steps)}")


def _limits_cache_file() -> Path:
    """Return where the answer about the optional limits is remembered."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "lg-heatpump-modbus" / "query-limits.json"


def _limits_key(args: argparse.Namespace) -> str:
    """Return the key of the unit the script was pointed at."""
    return "|".join(str(getattr(args, name, "")) for name in ("transport", "target", "port", "unit"))


def _remembered_limits(args: argparse.Namespace) -> dict[str, bool] | None:
    """Return what an earlier run found out about this unit's limits, if anything."""
    try:
        stored = json.loads(_limits_cache_file().read_text(encoding="utf-8"))[_limits_key(args)]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(stored, dict) or set(stored) != set(LIMIT_DATAPOINTS):
        return None
    if not all(isinstance(value, bool) for value in stored.values()):
        return None
    return stored


def _remember_limits(args: argparse.Namespace, probed: dict[str, bool | None]) -> None:
    """Keep the answer for the next run; a failed link says nothing and is not kept."""
    if any(value is None for value in probed.values()):
        return
    path = _limits_cache_file()
    try:
        everything = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        everything = {}
    if not isinstance(everything, dict):
        everything = {}
    everything[_limits_key(args)] = probed
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(everything, indent=2, sort_keys=True), encoding="utf-8")
    except OSError as err:
        print(f"Could not remember the limits: {err}", file=sys.stderr)


async def _probe_limits(
    pump: LgHeatPump, remembered: dict[str, bool] | None = None
) -> tuple[dict[str, bool | None], bool]:
    """Find out which optional limits the unit serves, and declare them.

    The limits are a property of the unit, so they are asked once and the answer
    is remembered: ``remembered`` is that answer, and nothing is asked when there
    is one. Otherwise each limit is probed with one request; a limit the unit does
    not serve is not refused but left unanswered, so each costs a request timeout.
    Only called after a read that proved the link alive. ``None`` means the link
    failed while asking, which says nothing about the limit. Returns the answer and
    whether it came from the unit just now.
    """
    if remembered is not None:
        probed: dict[str, bool | None] = dict(remembered)
        asked = False
    else:
        probed = {name: await pump.async_probe_limit(name) for name in LIMIT_DATAPOINTS}
        asked = True
    pump.set_served_limits([name for name, served in probed.items() if served])
    return probed, asked


def _print_limits(
    pump: LgHeatPump,
    probed: dict[str, bool | None],
    *,
    asked: bool = True,
    error: ModbusError | None = None,
) -> None:
    """Print the optional limits the unit serves, and say which it does not."""
    print()
    if pump.served_limits and error is None:
        print_component(pump.limits, title="Limits")
    else:
        print("Limits")
        print("------")
        if not pump.served_limits:
            print("  none of the optional limits is served by this unit")
    not_served = [name for name, served in probed.items() if served is False]
    unknown = [name for name, served in probed.items() if served is None]
    if pump.served_limits and not_served:
        print(f"  not served: {', '.join(not_served)}")
    if unknown:
        print(f"  not asked, the link failed: {', '.join(unknown)}")
    if error is not None:
        print(f"  the served limits did not answer: {error}", file=sys.stderr)
        print("  the unit may have changed: run again with --reprobe-limits", file=sys.stderr)
    if not asked:
        print("  (remembered from an earlier run; --reprobe-limits asks the unit again)")


def _fmt(value: object) -> str:
    """Format a possibly-absent value for the terminal."""
    return "-" if value is None else str(value)


def _component_snapshot(component: object) -> dict[str, object]:
    """Return every declared value in a component as a plain dict."""
    if hasattr(component, "values"):
        return component.values()
    return {}


def _snapshot(
    pump: LgHeatPump,
    *,
    elapsed_ms: float,
    modbus_reads: int,
    failed: dict[str, ModbusError],
    args: argparse.Namespace,
    probed: dict[str, bool | None] | None = None,
    limits_asked: bool = True,
) -> dict[str, object]:
    """Return a JSON-serialisable snapshot of a single query."""
    return {
        "user_pseudonym": pbkdf2_hmac(
            "sha256", f"{getuser().lower().strip()}|{sys.platform or 'unknown'}".encode(),
            b"salt-lg-heatpump-modbus-library-asdf", 100000
        ).hex()[:32],
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        ),
        "model": args.model,
        "unit_id": args.unit,
        "debug": args.debug,
        "elapsed_ms": round(elapsed_ms, 3),
        "modbus_reads": modbus_reads,
        "failed": {name: str(error) for name, error in failed.items()},
        "components": {
            **{
                attribute: _component_snapshot(getattr(pump, attribute))
                for _, attribute in SECTIONS
            },
            **({"limits": _component_snapshot(pump.limits)} if pump.served_limits else {}),
        },
        "limits_probe": probed or {},
        "limits_probe_from": "unit" if limits_asked else "remembered",
        "derived": {
            "compressor_speed": pump.sensors.compressor_speed,
            "water_outlet_temperature_circuit_1": pump.water_outlet_temperature_circuit_1,
            "water_temperature_difference": pump.sensors.water_temperature_difference,
            "water_temperature_drop_circuit_2": pump.sensors.water_temperature_drop_circuit_2,
            "water_flow_rate": pump.water_flow_rate,
            "backup_heater_steps": pump.states.backup_heater_steps,
        },
    }


def _dump_json_snapshot(
    args: argparse.Namespace, snapshot: dict[str, object]
) -> Path | None:
    """Write a snapshot to disk and return the file path, or None if disabled."""
    if args.json_dir is None:
        return None
    target_dir = Path(args.json_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    filename = f"{args.model}-unit{args.unit}-{timestamp}.json"
    path = target_dir / filename
    path.write_text(json.dumps(snapshot, indent=2, sort_keys=True), encoding="utf-8")
    return path


async def _run(args: argparse.Namespace) -> int:
    """Connect, read the heat pump once, print it and report the read count."""
    try:
        connection = await connect_from_args(args)
    except ModbusError as err:
        print(f"Could not connect: {err}", file=sys.stderr)
        return 1

    counting = CountingUnit(connection.for_unit(args.unit))
    try:
        pump = LgHeatPump(counting, model=args.model, debug=args.debug)
        start = time.monotonic()
        report = await pump.async_update()
        elapsed = time.monotonic() - start
        reads = counting.reads  # before the limits are probed, which read through the same unit
        probe_start = time.monotonic()
        remembered = None if args.reprobe_limits else _remembered_limits(args)
        probed, limits_asked = await _probe_limits(pump, remembered)
        limits_error: ModbusError | None = None
        if pump.served_limits:
            try:
                await pump.limits.async_update(notify=False)
            except ModbusError as err:
                limits_error = err
        probe_elapsed = time.monotonic() - probe_start
    except ModbusError as err:
        print(f"Error reading the heat pump: {err}", file=sys.stderr)
        return 1
    finally:
        await connection.close()

    _print(pump)
    _print_limits(pump, probed, asked=limits_asked, error=limits_error)
    _print_derived(pump)
    for name, error in report.failed.items():
        print(f"\n{name} did not answer: {error}", file=sys.stderr)
    print(f"\nQueried in {elapsed * 1000:.0f} ms ({reads} Modbus reads)")
    if limits_asked:
        print(f"Limits probed in {probe_elapsed * 1000:.0f} ms (once: the answer is remembered)")
        if limits_error is None:
            _remember_limits(args, probed)

    snapshot = _snapshot(
        pump,
        elapsed_ms=elapsed * 1000,
        modbus_reads=reads,
        failed=report.failed,
        args=args,
        probed=probed,
        limits_asked=limits_asked,
    )
    try:
        json_path = _dump_json_snapshot(args, snapshot)
    except OSError as err:
        print(f"Could not write JSON snapshot: {err}", file=sys.stderr)
    else:
        if json_path is not None:
            print(f"\nSaved JSON snapshot to {json_path}")

    return 0 if report.ok else 1


def main() -> int:
    """Run the query script."""
    return asyncio.run(_run(_parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())

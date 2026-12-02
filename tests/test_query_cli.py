"""The bundled query script parses its arguments and prints every sub-system."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
from modbus_connection import ModbusTimeoutError
from modbus_connection.mock import MockModbusUnit

from lg_heatpump_modbus import LIMIT_DATAPOINTS, LgHeatPump

SCRIPT = Path(__file__).resolve().parents[1] / "script" / "query.py"


def _load() -> ModuleType:
    """Import script/query.py as a module, without installing it."""
    spec = importlib.util.spec_from_file_location("lg_query", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def query() -> ModuleType:
    """Return the query script, imported once."""
    return _load()


def test_the_script_exists() -> None:
    assert SCRIPT.is_file()


def test_defaults(query: ModuleType) -> None:
    args = query._parse_args(["192.168.1.50"])

    assert args.unit == 1
    assert args.model == "therma_v"
    assert args.json_dir is None
    assert args.debug is False


def test_debug_flag_can_be_set(query: ModuleType) -> None:
    args = query._parse_args(["192.168.1.50", "--debug"])

    assert args.debug is True


def test_unit_and_model_can_be_chosen(query: ModuleType) -> None:
    args = query._parse_args(["192.168.1.50", "--unit", "3", "--model", "therma_v_heating_only"])

    assert args.unit == 3
    assert args.model == "therma_v_heating_only"
    assert args.json_dir is None


def test_json_dir_can_be_chosen(query: ModuleType, tmp_path: Path) -> None:
    args = query._parse_args(["192.168.1.50", "--json-dir", str(tmp_path)])

    assert args.json_dir == tmp_path


def test_an_unknown_model_is_rejected(query: ModuleType) -> None:
    with pytest.raises(SystemExit):
        query._parse_args(["192.168.1.50", "--model", "therma_x"])


def test_sections_cover_every_sub_system(query: ModuleType, pump: LgHeatPump) -> None:
    printed = {attribute for _, attribute in query.SECTIONS}

    assert printed == set(pump.component_names)


async def test_printing_a_read_heat_pump(
    query: ModuleType,
    pump: LgHeatPump,
    unit: MockModbusUnit,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await pump.async_update()

    query._print(pump)
    query._print_derived(pump)

    out = capsys.readouterr().out
    assert "Measurements" in out
    assert "outdoor_temperature" in out
    assert "-4.2" in out
    assert "3720" in out  # derived compressor speed
    assert "water flow rate                     17.2 l/min" in out


async def test_json_dump_snapshot(
    query: ModuleType,
    pump: LgHeatPump,
    unit: MockModbusUnit,
    tmp_path: Path,
) -> None:
    await pump.async_update()

    args = query._parse_args(["192.168.1.50", "--json-dir", str(tmp_path)])
    snapshot = query._snapshot(
        pump,
        elapsed_ms=123.4,
        modbus_reads=7,
        failed={},
        args=args,
    )
    path = query._dump_json_snapshot(args, snapshot)

    assert path is not None and path.parent == tmp_path
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["model"] == "therma_v"
    assert payload["debug"] is False
    assert payload["components"]["sensors"]["outdoor_temperature"] == -4.2
    assert payload["derived"]["compressor_speed"] == 3720
    assert payload["derived"]["water_flow_rate"] == 17.2
    assert payload["components"]["sensors"]["water_flow_rate_raw"] == 17.2


async def test_snapshot_lists_the_gated_flow_under_derived(
    query: ModuleType,
    pump: LgHeatPump,
    unit: MockModbusUnit,
) -> None:
    """With the pump off the snapshot keeps the reported 5.0 and derives 0.0."""
    unit.discrete_inputs[1] = False  # water pump
    unit.input[8] = 50  # water_flow_rate_raw -> 5.0 l/min, the range floor
    await pump.async_update()

    args = query._parse_args(["192.168.1.50"])
    snapshot = query._snapshot(pump, elapsed_ms=1.0, modbus_reads=7, failed={}, args=args)

    assert snapshot["components"]["sensors"]["water_flow_rate_raw"] == 5.0
    assert "water_flow_rate" not in snapshot["components"]["sensors"]
    assert snapshot["derived"]["water_flow_rate"] == 0.0


def test_absent_values_print_as_a_dash(query: ModuleType) -> None:
    assert query._fmt(None) == "-"
    assert query._fmt(42) == "42"


async def test_limits_the_unit_serves_are_printed_and_probed_once_each(
    query: ModuleType,
    pump: LgHeatPump,
    unit: MockModbusUnit,
    capsys: pytest.CaptureFixture[str],
) -> None:
    unit.holding[23] = 80
    unit.holding[24] = 125
    unit.coils[6] = True
    await pump.async_update()
    unit.read_events.clear()

    probed, asked = await query._probe_limits(pump)
    query._print_limits(pump, probed)

    assert asked is True
    assert probed == {"compressor_modulation_limit": True, "power_limit": True, "power_limit_enable": True}
    out = capsys.readouterr().out
    assert "Limits" in out
    assert "compressor_modulation_limit" in out
    assert "not served" not in out


async def test_a_unit_that_serves_no_limit_says_so_and_polls_none(
    query: ModuleType,
    pump: LgHeatPump,
    unit: MockModbusUnit,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The mock answers none of the three, like a unit that leaves them silent."""
    for address, space in ((23, "holding"), (24, "holding"), (6, "coil")):
        unit.fail_read(address, ModbusTimeoutError("silent"), register_type=space)
    await pump.async_update()

    probed, _ = await query._probe_limits(pump)
    query._print_limits(pump, probed)

    assert probed == {name: False for name in LIMIT_DATAPOINTS}
    assert pump.served_limits == ()
    assert "none of the optional limits is served" in capsys.readouterr().out


async def test_the_snapshot_lists_the_limit_probe(query: ModuleType, pump: LgHeatPump, unit: MockModbusUnit) -> None:
    unit.holding[23] = 80
    await pump.async_update()
    unit.fail_read(24, ModbusTimeoutError("silent"), register_type="holding")
    unit.fail_read(6, ModbusTimeoutError("silent"), register_type="coil")
    probed, asked = await query._probe_limits(pump)
    await pump.limits.async_update(notify=False)

    args = query._parse_args(["192.168.1.50"])
    snapshot = query._snapshot(
        pump, elapsed_ms=1.0, modbus_reads=1, failed={}, args=args, probed=probed, limits_asked=asked
    )

    assert snapshot["limits_probe_from"] == "unit"
    assert snapshot["limits_probe"] == {
        "compressor_modulation_limit": True,
        "power_limit": False,
        "power_limit_enable": False,
    }
    # like every restricted sub-system, the unserved ones are listed without a value
    assert snapshot["components"]["limits"] == {
        "compressor_modulation_limit": 80,
        "power_limit": None,
        "power_limit_enable": None,
    }


@pytest.fixture
def cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the remembered answer at a temporary directory."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    return tmp_path / "lg-heatpump-modbus" / "query-limits.json"


def test_the_answer_is_remembered_per_unit(query: ModuleType, cache: Path) -> None:
    here = query._parse_args(["192.168.1.50", "--unit", "33"])
    other = query._parse_args(["192.168.1.50", "--unit", "1"])
    answer = {"compressor_modulation_limit": True, "power_limit": False, "power_limit_enable": False}

    assert query._remembered_limits(here) is None
    query._remember_limits(here, answer)

    assert query._remembered_limits(here) == answer
    assert query._remembered_limits(other) is None
    assert json.loads(cache.read_text(encoding="utf-8"))


def test_an_answer_with_a_failed_link_is_not_remembered(query: ModuleType, cache: Path) -> None:
    args = query._parse_args(["192.168.1.50"])

    query._remember_limits(
        args, {"compressor_modulation_limit": None, "power_limit": False, "power_limit_enable": False}
    )

    assert not cache.exists()
    assert query._remembered_limits(args) is None


def test_an_unreadable_or_foreign_cache_is_ignored(query: ModuleType, cache: Path) -> None:
    args = query._parse_args(["192.168.1.50"])
    cache.parent.mkdir(parents=True)

    cache.write_text("not json", encoding="utf-8")
    assert query._remembered_limits(args) is None

    cache.write_text(json.dumps({query._limits_key(args): {"power_limit": "yes"}}), encoding="utf-8")
    assert query._remembered_limits(args) is None


async def test_a_remembered_answer_asks_the_unit_nothing_and_reads_only_what_is_served(
    query: ModuleType, pump: LgHeatPump, unit: MockModbusUnit
) -> None:
    unit.holding[23] = 80
    await pump.async_update()
    unit.read_events.clear()
    remembered = {"compressor_modulation_limit": True, "power_limit": False, "power_limit_enable": False}

    probed, asked = await query._probe_limits(pump, remembered)
    await pump.limits.async_update(notify=False)

    assert asked is False
    assert probed == remembered
    assert pump.served_limits == ("compressor_modulation_limit",)
    assert [(e.register_type, e.address) for e in unit.read_events] == [("holding", 23)]


def test_reprobing_can_be_asked_for(query: ModuleType) -> None:
    assert query._parse_args(["192.168.1.50"]).reprobe_limits is False
    assert query._parse_args(["192.168.1.50", "--reprobe-limits"]).reprobe_limits is True


async def test_a_remembered_limit_that_stopped_answering_points_to_the_flag(
    query: ModuleType,
    pump: LgHeatPump,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await pump.async_update()
    await query._probe_limits(
        pump, {"compressor_modulation_limit": True, "power_limit": False, "power_limit_enable": False}
    )

    query._print_limits(
        pump,
        {"compressor_modulation_limit": True, "power_limit": False, "power_limit_enable": False},
        asked=False,
        error=ModbusTimeoutError("silent"),
    )

    captured = capsys.readouterr()
    assert "--reprobe-limits" in captured.err
    assert "remembered from an earlier run" in captured.out

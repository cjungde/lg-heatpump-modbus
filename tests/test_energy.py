"""Undocumented lifetime energy counters on selected heat-pump models."""

from __future__ import annotations

import pytest
from modbus_connection import IllegalDataAddressError, ModbusTimeoutError
from modbus_connection.mock import MockModbusUnit

from lg_heatpump_modbus import (
    THERMA_V_ENERGY,
    THERMA_V_SINGLE_CIRCUIT_ENERGY,
    LgHeatPump,
    ModelDefinition,
)

# Lifetime counters read from an HM091MR, in Wh. Each value uses two registers, high word first.
CAPTURE = {38: 1_063_997, 40: 834_785, 42: 0, 44: 229_212, 50: 3_144_893}


def _seed_capture(unit: MockModbusUnit) -> None:
    for address, value in CAPTURE.items():
        unit.input[address] = value >> 16
        unit.input[address + 1] = value & 0xFFFF


@pytest.mark.parametrize("model", [THERMA_V_ENERGY, THERMA_V_SINGLE_CIRCUIT_ENERGY])
async def test_energy_counters_decode_as_kilowatt_hours(
    unit: MockModbusUnit, model: ModelDefinition
) -> None:
    _seed_capture(unit)
    pump = LgHeatPump(unit, model=model)

    report = await pump.async_update_readings()

    assert report.ok
    assert pump.energy.total_energy_usage == pytest.approx(1063.997)
    assert pump.energy.heating_energy_usage == pytest.approx(834.785)
    assert pump.energy.cooling_energy_usage == 0.0
    assert pump.energy.dhw_energy_usage == pytest.approx(229.212)
    assert pump.energy.total_heat_production == pytest.approx(3144.893)


async def test_the_counters_add_up_to_the_total(unit: MockModbusUnit) -> None:
    """The check that tells a right layout from one that is off by a register."""
    _seed_capture(unit)
    pump = LgHeatPump(unit, model=THERMA_V_ENERGY)

    await pump.async_update_readings()

    assert pump.energy.total_energy_usage == pytest.approx(
        pump.energy.heating_energy_usage
        + pump.energy.cooling_energy_usage
        + pump.energy.dhw_energy_usage
    )


async def test_the_block_is_read_in_one_request_from_input_38(
    unit: MockModbusUnit,
) -> None:
    _seed_capture(unit)
    pump = LgHeatPump(unit, model=THERMA_V_ENERGY)

    await pump.async_update_readings()

    assert pump.energy.require_metadata_for("total_energy_usage").address == 38
    assert pump.energy.require_metadata_for("total_heat_production").address == 50
    assert (unit.read_events[-1].address, unit.read_events[-1].count) == (38, 14)


async def test_energy_respects_excluded_counters(unit: MockModbusUnit) -> None:
    unit.input.update({50: 0x0030, 51: 0x003D})
    pump = LgHeatPump(
        unit,
        model=THERMA_V_ENERGY,
        excluded_datapoints=[
            "total_energy_usage",
            "heating_energy_usage",
            "cooling_energy_usage",
            "dhw_energy_usage",
        ],
    )

    await pump.async_update_readings()

    assert pump.energy.total_heat_production == pytest.approx(3145.789)
    assert (unit.read_events[-1].address, unit.read_events[-1].count) == (50, 2)


async def test_a_unit_refusing_energy_counters_keeps_other_readings(
    unit: MockModbusUnit,
) -> None:
    pump = LgHeatPump(unit, model=THERMA_V_ENERGY)
    unit.fail_read(38, IllegalDataAddressError(), register_type="input")

    report = await pump.async_update_readings()

    assert report.updated == ["sensors", "states"]
    assert set(report.failed) == {"energy"}
    assert pump.sensors.outdoor_temperature == -4.2
    assert pump.energy.total_energy_usage is None


async def test_a_silent_energy_block_times_out_without_stopping_other_readings(
    unit: MockModbusUnit,
) -> None:
    pump = LgHeatPump(unit, model=THERMA_V_ENERGY)
    unit.fail_read(38, ModbusTimeoutError(), register_type="input")

    report = await pump.async_update_readings()

    assert report.updated == ["sensors", "states"]
    assert set(report.failed) == {"energy"}
    assert pump.sensors.outdoor_temperature == -4.2
    assert pump.energy.total_energy_usage is None

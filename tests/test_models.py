"""Device models describe variants as data, not as code."""

from __future__ import annotations

import pytest

from lg_heatpump_modbus import (
    MODELS,
    THERMA_V,
    THERMA_V_ENERGY,
    THERMA_V_HEATING_ONLY,
    THERMA_V_SINGLE_CIRCUIT,
    THERMA_V_SINGLE_CIRCUIT_ENERGY,
    THERMA_V_SINGLE_CIRCUIT_HEATING_ONLY,
    LgHeatPump,
    ModelDefinition,
    get_model,
)
from lg_heatpump_modbus.configurations.models import (
    CIRCUIT_2_DATAPOINTS,
    DHW_DATAPOINTS,
    ENERGY_DATAPOINTS,
    SOLAR_DATAPOINTS,
)


def test_every_model_is_registered_under_its_key() -> None:
    assert set(MODELS) == {
        "therma_v",
        "therma_v_energy",
        "therma_v_single_circuit",
        "therma_v_single_circuit_energy",
        "therma_v_single_circuit_heating_only",
        "therma_v_heating_only",
    }
    for key, model in MODELS.items():
        assert model.key == key


def test_get_model_returns_the_registered_definition() -> None:
    assert get_model("therma_v") is THERMA_V


def test_get_model_rejects_an_unknown_key() -> None:
    with pytest.raises(ValueError, match="Unknown model"):
        get_model("therma_x")


def test_the_full_model_excludes_only_energy_datapoints() -> None:
    assert THERMA_V.excluded_datapoints == ENERGY_DATAPOINTS


def test_energy_counter_model_only_adds_energy_datapoints() -> None:
    assert THERMA_V_ENERGY.excluded_datapoints == frozenset()
    assert all(THERMA_V_ENERGY.serves(name) for name in ENERGY_DATAPOINTS)
    assert all(not THERMA_V.serves(name) for name in ENERGY_DATAPOINTS)


def test_single_circuit_energy_model_keeps_energy_and_excludes_optional_features() -> None:
    assert THERMA_V_SINGLE_CIRCUIT_ENERGY.circuits == 1
    assert (
        THERMA_V_SINGLE_CIRCUIT_ENERGY.excluded_datapoints | ENERGY_DATAPOINTS
        == THERMA_V_SINGLE_CIRCUIT.excluded_datapoints
    )
    assert all(
        THERMA_V_SINGLE_CIRCUIT_ENERGY.serves(name) for name in ENERGY_DATAPOINTS
    )
    assert all(
        not THERMA_V_SINGLE_CIRCUIT_ENERGY.serves(name)
        for name in CIRCUIT_2_DATAPOINTS | SOLAR_DATAPOINTS | {"mixing_pump"}
    )


def test_a_single_circuit_model_excludes_circuit_2() -> None:
    excluded = THERMA_V_SINGLE_CIRCUIT.excluded_datapoints

    assert CIRCUIT_2_DATAPOINTS <= excluded
    assert SOLAR_DATAPOINTS <= excluded
    assert not DHW_DATAPOINTS & excluded


def test_the_circuit_2_temperature_drop_follows_circuit_2() -> None:
    """It is worked out from the circuit 2 outlet, so a one-circuit model leaves it out."""
    assert not THERMA_V_SINGLE_CIRCUIT.serves("water_temperature_drop_circuit_2")
    assert THERMA_V.serves("water_temperature_drop_circuit_2")
    assert THERMA_V_HEATING_ONLY.serves("water_temperature_drop_circuit_2")


#: Values the library works out from others, with the datapoints they need.
DERIVED_FROM = {
    "water_temperature_drop_circuit_2": ("water_outlet_temperature", "water_outlet_temperature_circuit_2"),
    "water_temperature_difference": ("water_inlet_temperature", "water_outlet_temperature"),
    "water_outlet_temperature_circuit_1": ("water_outlet_temperature",),
}


@pytest.mark.parametrize("model", MODELS.values(), ids=list(MODELS))
@pytest.mark.parametrize("derived", DERIVED_FROM)
def test_a_derived_value_is_served_only_where_its_inputs_are(model: ModelDefinition, derived: str) -> None:
    """A model that drops an input must drop what is worked out from it."""
    if model.serves(derived):
        assert all(model.serves(name) for name in DERIVED_FROM[derived]), derived


def test_a_heating_only_model_excludes_hot_water() -> None:
    assert DHW_DATAPOINTS <= THERMA_V_HEATING_ONLY.excluded_datapoints


def test_supported_keeps_declaration_order() -> None:
    names = ("dhw_tank_temperature", "outdoor_temperature", "dhw_target_temperature")

    assert THERMA_V_HEATING_ONLY.supported(names) == ("outdoor_temperature",)


def test_the_single_circuit_heating_only_model_excludes_everything_optional() -> None:
    model = THERMA_V_SINGLE_CIRCUIT_HEATING_ONLY

    assert model.circuits == 1
    assert not model.has_dhw
    assert (
        model.excluded_datapoints
        >= CIRCUIT_2_DATAPOINTS | DHW_DATAPOINTS | SOLAR_DATAPOINTS | {"mixing_pump"}
    )
    assert MODELS["therma_v_single_circuit_heating_only"] is model


def test_a_model_cannot_claim_three_circuits() -> None:
    with pytest.raises(ValueError, match="1 or 2 circuits"):
        ModelDefinition(key="odd", name="Odd", circuits=3)


def test_a_model_can_be_named_by_key(unit: object) -> None:
    pump = LgHeatPump(unit, model="therma_v_single_circuit")  # type: ignore[arg-type]

    assert pump.model is THERMA_V_SINGLE_CIRCUIT
    assert pump.model_name == "LG Therma V (single circuit)"


def test_naming_an_unknown_model_raises(unit: object) -> None:
    with pytest.raises(ValueError, match="Unknown model"):
        LgHeatPump(unit, model="therma_x")  # type: ignore[arg-type]


def test_a_new_variant_needs_no_code(unit: object) -> None:
    """A variant is a ModelDefinition; nothing else has to change."""
    variant = ModelDefinition(
        key="oem_variant",
        name="OEM variant",
        circuits=1,
        has_solar=False,
        has_mixing_valve=False,
        has_refrigerant_diagnostics=False,
    )

    pump = LgHeatPump(unit, model=variant)  # type: ignore[arg-type]

    assert pump.model_name == "OEM variant"
    assert pump.serves("refrigerant_high_pressure") is False
    assert pump.serves("water_outlet_temperature") is True


def test_the_heat_pump_reports_its_identity(pump: LgHeatPump) -> None:
    assert pump.manufacturer == "LG"
    assert pump.model_name == "LG Therma V"
    assert pump.component_names == (
        "info",
        "sensors",
        "states",
        "controls",
        "switches",
    )


def test_the_default_model_does_not_expose_energy_datapoints(unit: object) -> None:
    pump = LgHeatPump(unit)  # type: ignore[arg-type]

    assert "energy" not in pump.component_names
    assert all(not pump.serves(name) for name in ENERGY_DATAPOINTS)

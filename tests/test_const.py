"""Test the const module."""

import json
from pathlib import Path

from custom_components.heating_curve_optimizer.const import (
    DEFAULT_VENTILATION_TYPE,
    VENTILATION_TYPES,
    calculate_htc_from_energy_label,
    calculate_ventilation_htc,
)

INTEGRATION = Path(__file__).parents[1] / "custom_components/heating_curve_optimizer"


def test_calculate_ventilation_htc_natural():
    """Test ventilation HTC calculation for natural ventilation."""
    htc = calculate_ventilation_htc(
        area_m2=150,
        ventilation_type="natural",
        ceiling_height=2.5,
    )
    # Volume = 150 * 2.5 = 375 m³
    # ACH = 0.3 (natural) + 0.45 (leakage, label C) = 0.75
    # H_v = 1.2 * 1.005 * 375 * 0.75 / 3.6 ≈ 94.2 W/K
    assert 93 < htc < 95


def test_calculate_ventilation_htc_mechanical_exhaust():
    """Test ventilation HTC for mechanical exhaust."""
    htc = calculate_ventilation_htc(
        area_m2=150,
        ventilation_type="mechanical_exhaust",
        ceiling_height=2.5,
    )
    assert htc > 0


def test_calculate_ventilation_htc_balanced():
    """Test ventilation HTC for balanced ventilation."""
    htc = calculate_ventilation_htc(
        area_m2=150,
        ventilation_type="balanced",
        ceiling_height=2.5,
    )
    assert htc > 0


def test_calculate_ventilation_htc_heat_recovery():
    """Test ventilation HTC for heat recovery ventilation."""
    htc = calculate_ventilation_htc(
        area_m2=150,
        ventilation_type="heat_recovery",
        ceiling_height=2.5,
    )
    # Heat recovery should have lower HTC due to efficiency
    assert htc > 0
    natural_htc = calculate_ventilation_htc(150, "natural", 2.5)
    assert htc < natural_htc


def test_calculate_ventilation_htc_invalid_type():
    """Test ventilation HTC with invalid ventilation type."""
    # Should fallback to default (natural)
    htc = calculate_ventilation_htc(
        area_m2=150,
        ventilation_type="invalid_type",
        ceiling_height=2.5,
    )
    # Should return same as natural ventilation
    natural_htc = calculate_ventilation_htc(150, DEFAULT_VENTILATION_TYPE, 2.5)
    assert htc == natural_htc


def test_calculate_htc_from_energy_label_a_plus():
    """Test HTC calculation for A+ label."""
    htc = calculate_htc_from_energy_label(
        energy_label="A+",
        area_m2=150,
        ventilation_type="natural",
        ceiling_height=2.5,
    )
    assert htc > 0
    # A+ should have lower HTC than C
    htc_c = calculate_htc_from_energy_label(
        energy_label="C",
        area_m2=150,
        ventilation_type="natural",
        ceiling_height=2.5,
    )
    assert htc < htc_c


def test_calculate_htc_from_energy_label_c():
    """Test HTC calculation for C label."""
    htc = calculate_htc_from_energy_label(
        energy_label="C",
        area_m2=150,
        ventilation_type="natural",
        ceiling_height=2.5,
    )
    assert htc > 0


def test_calculate_htc_from_energy_label_g():
    """Test HTC calculation for G label."""
    htc = calculate_htc_from_energy_label(
        energy_label="G",
        area_m2=150,
        ventilation_type="natural",
        ceiling_height=2.5,
    )
    assert htc > 0
    # G should have poor insulation
    assert htc > 200  # High HTC value


def test_calculate_htc_with_different_ventilation():
    """Test that ventilation type affects HTC."""
    htc_natural = calculate_htc_from_energy_label(
        energy_label="C",
        area_m2=150,
        ventilation_type="natural",
        ceiling_height=2.5,
    )
    htc_hr = calculate_htc_from_energy_label(
        energy_label="C",
        area_m2=150,
        ventilation_type="heat_recovery",
        ceiling_height=2.5,
    )
    # Heat recovery should result in lower total HTC
    assert htc_hr < htc_natural


def test_calculate_htc_with_zero_degree_days():
    """Test HTC calculation with zero heating degree days."""
    # Should fallback to default heating degree days
    htc = calculate_htc_from_energy_label(
        energy_label="C",
        area_m2=150,
        ventilation_type="natural",
        ceiling_height=2.5,
        heating_degree_days=0,
    )
    assert htc > 0


def test_ventilation_types_all_have_ach():
    """Every ventilation type has an air change rate and a label in the form."""
    strings = json.loads((INTEGRATION / "strings.json").read_text(encoding="utf-8"))
    assert set(VENTILATION_TYPES) == set(
        strings["selector"]["ventilation_type"]["options"]
    )
    for data in VENTILATION_TYPES.values():
        assert "ach" in data
        assert data["ach"] > 0


def test_calculate_htc_different_ceiling_heights():
    """Test HTC calculation with different ceiling heights."""
    htc_low = calculate_htc_from_energy_label(
        energy_label="C",
        area_m2=150,
        ventilation_type="natural",
        ceiling_height=2.0,
    )
    htc_high = calculate_htc_from_energy_label(
        energy_label="C",
        area_m2=150,
        ventilation_type="natural",
        ceiling_height=3.0,
    )
    # Higher ceiling = larger volume = more ventilation heat loss
    assert htc_high > htc_low


def test_leakage_follows_the_label():
    """A better label means a tighter envelope: less ventilation loss."""
    tight = calculate_ventilation_htc(150, "natural", 2.5, energy_label="A+")
    leaky = calculate_ventilation_htc(150, "natural", 2.5, energy_label="G")
    assert tight < leaky
    # ACH 0.3 + 0.2 = 0.5 -> 1.2 * 1.005 * 375 * 0.5 / 3.6 ≈ 62.8 W/K
    assert 62 < tight < 64


def test_heat_recovery_only_reduces_the_system_flow():
    """Leakage is not recovered, so WTW never removes the whole loss."""
    hr = calculate_ventilation_htc(150, "heat_recovery", 2.5, energy_label="A+")
    leakage_only = 1.2 * 1.005 * 375 * 0.2 / 3.6
    assert (
        leakage_only
        < hr
        < calculate_ventilation_htc(150, "balanced", 2.5, energy_label="A+")
    )


def test_a_plus_natural_matches_a_measured_house():
    """159 m² A+ with natural ventilation, measured 150-175 W/K."""
    htc = calculate_htc_from_energy_label("A+", 159, ventilation_type="natural")
    assert 150 < htc < 170


def test_label_estimates_rise_with_worse_labels():
    """Every worse NTA 8800 class loses at least as much heat."""
    from custom_components.heating_curve_optimizer.const import ENERGY_LABELS

    htcs = [calculate_htc_from_energy_label(label, 150) for label in ENERGY_LABELS]
    assert htcs == sorted(htcs)
    assert len(set(htcs)) == len(htcs) - 1  # only A++++ and A+++ coincide


def test_a_plus_four_is_estimated_as_a_plus_three():
    """Below zero EP2 says solar panels, not insulation."""
    assert calculate_htc_from_energy_label("A++++", 150) == (
        calculate_htc_from_energy_label("A+++", 150)
    )

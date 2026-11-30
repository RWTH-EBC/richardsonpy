#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Tests of the numba-compiled electric load simulation (fast_el_load_wrapper).

Tests that need compiled kernels are skipped without numba. The kernel logic
tests (shape, statistics) also run without numba: the kernels then run as
plain Python, which is slow but checks the port itself.
"""
import logging
import math
import os
import random
import subprocess
import sys

import numpy as np
import pytest

import richardsonpy
import richardsonpy.classes.appliance as app_model
import richardsonpy.classes.electric_load as eload
import richardsonpy.classes.fast_el_load_wrapper as fast_wrapper
import richardsonpy.classes.lighting as light_model
import richardsonpy.classes.occupancy as occ_model
import richardsonpy.classes.stochastic_el_load_wrapper as wrap

needs_numba = pytest.mark.skipif(not fast_wrapper.FAST_AVAILABLE,
                                 reason="numba is not installed")

MINUTES_PER_DAY = 1440
SRC_PATH = os.path.dirname(richardsonpy.__file__)


def _irradiance_day(day):
    """Synthetic horizontal irradiance in W/m2 (1 minute resolution)."""
    amplitude = 450.0 + 350.0 * math.cos(2.0 * math.pi * (day - 172) / 365.0)
    minutes = np.arange(MINUTES_PER_DAY)
    daylight = (minutes >= 360) & (minutes < 1080)
    return np.maximum(0.0, amplitude * np.sin(np.pi * (minutes - 360) / 720.0)) * daylight


def _household(seed, nb_occ, n_days):
    """Appliances, light bulbs and occupancy of one apartment (seeded)."""
    random.seed(seed)
    np.random.seed(seed)
    appliances = app_model.Appliances(
        os.path.join(SRC_PATH, "inputs", "Appliances.csv"),
        annual_consumption=3000, randomize_appliances=True, max_iter=15,
        prev_heat_dev=True)
    lights = light_model.load_lighting_profile(
        filename=os.path.join(SRC_PATH, "inputs", "LightBulbs.csv"),
        index=seed % 100)
    occupancy = np.asarray(occ_model.Occupancy(nb_occ, 1, n_days).occupancy)
    return appliances, lights, occupancy


def _simulate(profile, occupancy, n_days):
    """Run power_sim for n_days; returns arrays (n_days x 1440)."""
    results = [profile.power_sim(irradiation=_irradiance_day(day),
                                 weekend=(day + 1) % 7 in (0, 6), day=day,
                                 occupancy=occupancy[144 * day:144 * (day + 1)])
               for day in range(n_days)]
    return [np.array(part) for part in zip(*results)]


def _fast_days(n_days=3):
    """Fixed household and seed; returns FastElectricityProfile results (3 x n_days x 1440)."""
    appliances, lights, occupancy = _household(seed=21, nb_occ=4, n_days=n_days)
    profile = fast_wrapper.FastElectricityProfile(appliances, lights)
    random.seed(2024)
    return np.array(_simulate(profile, occupancy, n_days))


@pytest.fixture
def fast_class(monkeypatch):
    """FastElectricityProfile; without numba its kernels run as plain Python."""
    if not fast_wrapper.FAST_AVAILABLE:
        monkeypatch.setattr(fast_wrapper, "FAST_AVAILABLE", True)
    return fast_wrapper.FastElectricityProfile


@pytest.fixture
def household():
    return _household(seed=7, nb_occ=3, n_days=3)


def test_get_class_without_fast_returns_original():
    assert fast_wrapper.get_electricity_profile_class(False) is wrap.ElectricityProfile


def test_fallback_without_numba_warns_once(monkeypatch, caplog):
    monkeypatch.setattr(fast_wrapper, "FAST_AVAILABLE", False)
    monkeypatch.setattr(fast_wrapper, "_fallback_warned", False)
    with caplog.at_level(logging.WARNING, logger=fast_wrapper.__name__):
        first = fast_wrapper.get_electricity_profile_class(True)
        second = fast_wrapper.get_electricity_profile_class(True)
    assert first is wrap.ElectricityProfile and second is wrap.ElectricityProfile
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "fast_el_profiles requested" in warnings[0].getMessage()


def test_fast_profile_raises_without_numba(monkeypatch, household):
    monkeypatch.setattr(fast_wrapper, "FAST_AVAILABLE", False)
    appliances, lights, _ = household
    with pytest.raises(RuntimeError, match="not available"):
        fast_wrapper.FastElectricityProfile(appliances, lights)


def test_warm_up_without_numba_is_noop(monkeypatch):
    monkeypatch.setattr(fast_wrapper, "FAST_AVAILABLE", False)
    assert fast_wrapper.warm_up() == 0.0


def test_power_sim_shape_and_sum(fast_class, household):
    appliances, lights, occupancy = household
    total, light, app = _simulate(fast_class(appliances, lights), occupancy, 3)
    assert total.shape == light.shape == app.shape == (3, MINUTES_PER_DAY)
    np.testing.assert_allclose(total, light + app)
    assert (light >= 0).all() and (app >= 0).all()
    assert total.sum() > 0


def test_non_integer_occupancy_raises(fast_class, household):
    appliances, lights, _ = household
    profile = fast_class(appliances, lights)
    with pytest.raises(ValueError, match="integer"):
        profile.power_sim(irradiation=_irradiance_day(0), weekend=False, day=0,
                          occupancy=np.full(144, 0.5))


def test_reproducible_with_random_seed(fast_class, household):
    appliances, lights, occupancy = household
    profile = fast_class(appliances, lights)
    random.seed(1)
    first = _simulate(profile, occupancy, 2)[0]
    random.seed(1)
    second = _simulate(profile, occupancy, 2)[0]
    random.seed(2)
    other = _simulate(profile, occupancy, 2)[0]
    np.testing.assert_array_equal(first, second)
    assert not np.array_equal(first, other)


def test_statistically_close_to_original(fast_class):
    """Mean daily energy and peak of both versions agree within 10 %."""
    n_days = 20
    energy = {"original": [], "fast": []}
    peaks = {"original": [], "fast": []}
    for flat in range(4):
        appliances, lights, occupancy = _household(seed=100 + flat,
                                                   nb_occ=flat % 5 + 1,
                                                   n_days=n_days)
        for key, cls in (("original", wrap.ElectricityProfile), ("fast", fast_class)):
            random.seed(1000 + flat)
            total = _simulate(cls(appliances, lights), occupancy, n_days)[0]
            energy[key].append(total.sum(axis=1))
            peaks[key].append(total.max(axis=1))
    for values in (energy, peaks):
        original = np.mean(values["original"])
        fast = np.mean(values["fast"])
        assert abs(fast - original) / original < 0.10


@needs_numba
def test_numpy_global_random_state_unchanged(household):
    """numba's generator is separate from numpy's global random state."""
    appliances, lights, occupancy = household
    profile = fast_wrapper.FastElectricityProfile(appliances, lights)
    np.random.seed(5)
    expected = np.random.random()
    np.random.seed(5)
    _simulate(profile, occupancy, 1)
    assert np.random.random() == expected


@needs_numba
def test_warm_up_keeps_random_states():
    random.seed(3)
    np.random.seed(3)
    python_state = random.getstate()
    numpy_state = np.random.get_state()[1].copy()
    assert fast_wrapper.warm_up() >= 0.0
    assert random.getstate() == python_state
    np.testing.assert_array_equal(np.random.get_state()[1], numpy_state)


@needs_numba
def test_compiled_matches_pure_python_kernels(tmp_path):
    """
    Compiled kernels give the same results as the same kernels run as plain Python.

    The plain Python run happens in a subprocess with NUMBA_DISABLE_JIT=1; there the
    kernels draw from numpy's global generator, which numba's generator reproduces
    for the same seed. Small tolerances allow for rounding differences of math
    functions between the compiled code and Python.
    """
    out_file = tmp_path / "pure_python.npy"
    code = ("import importlib.util, sys\n"
            "import numpy as np\n"
            "spec = importlib.util.spec_from_file_location('fast_test_module', sys.argv[1])\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "np.save(sys.argv[2], module._fast_days())\n")
    env = dict(os.environ, NUMBA_DISABLE_JIT="1")
    # Make the richardsonpy of this repository importable in the subprocess
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [repo_root, env.get("PYTHONPATH")]))
    subprocess.run([sys.executable, "-c", code, os.path.abspath(__file__), str(out_file)],
                   env=env, check=True, timeout=600)

    pure_python = np.load(out_file)
    compiled = _fast_days()
    assert compiled.shape == pure_python.shape
    np.testing.assert_allclose(compiled, pure_python, rtol=1e-9, atol=1e-6)


@needs_numba
def test_electric_load_with_fast_el_profiles():
    """Full year with ElectricLoad(fast_el_profiles=True)."""
    random.seed(11)
    np.random.seed(11)
    occupancy = occ_model.Occupancy(number_occupants=3).occupancy
    q_direct = np.zeros(8760 * 60)
    q_diffuse = np.concatenate([_irradiance_day(day) for day in range(365)])
    load = eload.ElectricLoad(occ_profile=occupancy, total_nb_occ=3,
                              q_direct=q_direct, q_diffuse=q_diffuse,
                              fast_el_profiles=True)
    assert isinstance(load.wrapper, fast_wrapper.FastElectricityProfile)
    assert len(load.loadcurve) == 365 * MINUTES_PER_DAY
    annual_kwh = load.loadcurve.sum() * 60 / 3.6e6
    assert 500 < annual_kwh < 20000

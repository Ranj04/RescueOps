from copy import deepcopy

import pytest

from chaos import apply_chaos


@pytest.fixture
def observable() -> dict:
    return {
        "id": "INC-TEST",
        "telemetry": {
            "logs": ["error"],
            "metrics": {"error_rate": 0.5},
            "deploys": [{"version": "v2"}],
        },
    }


@pytest.mark.parametrize("config", [None, {}])
def test_no_chaos_returns_observable_unchanged(observable, config) -> None:
    assert apply_chaos(observable, config) is observable


def test_disabled_sources_use_empty_equivalents(observable) -> None:
    degraded = apply_chaos(
        observable,
        {"disable_sources": ["logs", "metrics", "deploys"]},
    )

    assert degraded["telemetry"] == {"logs": [], "metrics": {}, "deploys": []}


def test_apply_chaos_does_not_mutate_input(observable) -> None:
    original = deepcopy(observable)

    degraded = apply_chaos(observable, {"disable_sources": ["logs"]})

    assert observable == original
    assert degraded is not observable
    assert degraded["telemetry"] is not observable["telemetry"]


def test_unknown_sources_are_ignored(observable) -> None:
    degraded = apply_chaos(observable, {"disable_sources": ["traces"]})

    assert degraded == observable


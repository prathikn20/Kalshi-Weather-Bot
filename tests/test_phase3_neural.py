"""Torch runs only in children so the existing Linux compactor RSS test is isolated."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


def child(check, *args):
    result = subprocess.run(
        [sys.executable, "scripts/neural_checks.py", check, *map(str, args)],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_future_rows_never_change_predictions_refits_scalers_or_rolling_errors_in_generated_data():
    child("future_generated")


def test_future_rows_never_change_predictions_on_real_validation_dates():
    root = Path(os.environ.get("KWB_NEURAL_REAL_ROOT", "/Users/prathik/code/Kalshi-Weather-Bot"))
    if not (root / "data/nbm_text/nbm-manifest.json").exists():
        pytest.skip("Real local validation oracle; generated cases always run in CI")
    child("real_future", root)


def test_every_training_row_uses_forecasts_visible_at_its_own_decision_time():
    child("own_forecasts")


def test_rolling_errors_use_only_final_labels_visible_at_the_rows_own_decision_time():
    child("rolling")


def test_no_date_is_shared_by_training_and_early_stopping_for_any_station():
    child("split")


def test_identical_seeds_and_inputs_produce_identical_predictions_in_fresh_processes(tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    child("fit_file", a)
    child("fit_file", b)
    assert a.read_bytes() == b.read_bytes()


def test_normal_and_mixture_crps_and_gradients_match_independent_numerics():
    child("crps")


def test_ensemble_cdfs_obey_the_contract_and_are_constant_between_integers():
    child("cdf")


def test_station_embeddings_recover_known_station_biases_and_spreads_better_than_no_embedding():
    child("embedding")


def test_missing_required_inputs_produce_no_prediction_and_an_explicit_ledger_reason():
    child("missing")


def test_selection_refuses_every_target_date_after_october_twenty_third_2024(tmp_path):
    from datetime import date

    from kwb.eval.neural import run_validation

    with pytest.raises(ValueError, match="never after"):
        run_validation(tmp_path, tmp_path, 1, [date(2024, 10, 24)])
    assert not list(tmp_path.iterdir())


def test_a_second_test_scoring_is_refused_even_with_a_different_output_path(tmp_path):
    from kwb.eval.neural import claim_test

    claim_test(tmp_path, tmp_path / "a", "abc")
    with pytest.raises(FileExistsError):
        claim_test(tmp_path, tmp_path / "b", "abc")


def test_stage_two_trains_on_all_visible_dates_for_the_selected_epochs_and_supplies_predictions():
    child("stage_two")


def test_parallel_process_fits_are_identical_to_serial_fits():
    child("parallel")


def test_stage_two_never_receives_labels_unavailable_at_the_quarterly_refit():
    child("stage_two_cutoff")


def test_scaling_uses_only_the_correct_stage_dates_and_eligible_values():
    child("scaling_dates")


def test_exactly_eight_candidates_have_the_approved_features_architectures_outputs_and_seeds():
    from kwb.forecast.neural.config import CANDIDATES, SEEDS

    assert len(CANDIDATES) == 8
    assert {(c.feature_set, c.hidden_layers, c.output) for c in CANDIDATES} == {
        (f, h, o) for f in ("S", "L") for h in ((32,), (64, 32)) for o in ("normal", "mixture")
    }
    assert all(c.seeds == SEEDS and len(c.seeds) == 5 for c in CANDIDATES)


def test_primary_comparison_weights_dates_equally_and_requires_four_common_stations():
    from kwb.eval.neural_comparison import paired_crps

    neural, baseline = [], []
    for i in range(8):
        for j in range(4 if i < 7 else 3):
            baseline.append(
                dict(day=f"2025-01-{i + 1:02}", station=str(j), observation=60, crps=2.0)
            )
            neural.append(
                dict(day=f"2025-01-{i + 1:02}", station=str(j), observation=60, crps=1.0 + i / 10)
            )
    result = paired_crps(neural, baseline)
    assert len(result["primary"]["daily"]) == 7
    assert abs(result["primary"]["mean_difference"] + 0.7) < 1e-12
    assert result["primary"]["seed"] == 20261217 and result["primary"]["resamples"] == 10000
    assert result["primary"]["verdict"] == "the neural model beats Baseline 2"


def test_the_seven_city_adapter_includes_nyc_without_changing_the_old_experiment():
    from kwb.eval import blend
    from kwb.eval.neural_comparison import seven_city_panel
    from kwb.forecast.neural.config import STATIONS

    ps = {str(i): 1 / 6 for i in range(6)}
    reports = {
        s: dict(
            rows=[
                dict(
                    day="2025-01-01",
                    model_probabilities=ps,
                    market_probabilities=ps,
                    settled_key="0",
                )
            ]
        )
        for s in STATIONS
    }
    panel = seven_city_panel(reports, STATIONS)
    assert {r["station"] for r in panel} == set(STATIONS)
    assert blend.choose_weight(panel)["weight"] == 0
    with pytest.raises(ValueError, match="KNYC"):
        blend.aligned_panel(reports, STATIONS)


def test_every_successful_prediction_is_frozen_before_the_first_test_scoring_label_lookup(
    tmp_path, monkeypatch
):
    import json
    from datetime import date

    from kwb.eval import neural_test as module
    from kwb.forecast.neural.config import CANDIDATES, STATIONS
    from kwb.forecast.neural.distributions import IntegerNormalMixture

    output = tmp_path / "output"
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(dict(selected=CANDIDATES[0].to_dict(), validation_beats_baseline2=True))
    )
    monkeypatch.setattr(module, "verify_config", lambda *args: "abc")

    class Guard:
        def __init__(self, *args):
            pass

        def check(self, *args):
            pass

    monkeypatch.setattr(module, "Resources", Guard)
    days = [date(2024, 10, 24), date(2024, 10, 25)]
    monkeypatch.setattr(module, "dates", lambda *args: days)
    monkeypatch.setattr(module, "setup", lambda *args: (object(), None, None, None))

    class Model:
        def __init__(self, *args, **kwargs):
            pass

        def predict(self, *args):
            return IntegerNormalMixture((1.0,), (60.0,), (2.0,), 60.0, 100)

    monkeypatch.setattr(module, "NeuralForecaster", Model)

    class Checked(Exception):
        pass

    class ScoringStore:
        def __init__(self, *args):
            pass

        def get_frozen_predictions(self, station, as_of):
            from kwb.store import Store

            return Store(output).get_frozen_predictions(station, as_of)

        def get_climate_highs(self, *args):
            document = json.loads((output / "predictions.json").read_bytes())
            assert len(document["predictions"]) == len(days) * len(STATIONS)
            assert (output / "frozen-manifest.json").exists()
            assert (output / "predictions.json").stat().st_mode & 0o222 == 0
            raise Checked

    monkeypatch.setattr(module, "Store", ScoringStore)
    with pytest.raises(Checked):
        module.score_test_once(tmp_path, output, config, "abc", 1)


def test_the_linux_lock_uses_cpu_torch_without_cuda_dependencies():
    import tomllib

    lock = tomllib.loads(Path("uv.lock").read_text())
    packages = lock["package"]
    assert not any(p["name"].startswith(("nvidia-", "triton")) for p in packages)
    cpu = [p for p in packages if p["name"] == "torch" and p["version"].endswith("+cpu")]
    assert cpu and all("/whl/cpu" in p["source"]["registry"] for p in cpu)
    child("cpu")


def test_disk_measurements_preserve_disappearing_temporary_file_metadata_and_reject_other_errors(
    tmp_path, monkeypatch
):
    import json
    from types import SimpleNamespace

    from kwb.eval import neural

    state = tmp_path / "state/phase3-neural"
    state.mkdir(parents=True)
    (state / "disk-baseline.json").write_text(json.dumps({str(tmp_path): 0}))
    monkeypatch.setattr(
        neural.shutil, "disk_usage", lambda path: SimpleNamespace(free=20_000_000_000)
    )
    monkeypatch.setattr(
        neural.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1,
            stderr="du: transient: No such file or directory\n",
            stdout=f"1\t{tmp_path}\n",
        ),
    )
    result = neural.Resources(tmp_path, tmp_path).check()
    assert result["transient_disappearances"] and result["growth"] == 1024
    monkeypatch.setattr(
        neural.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stderr="permission denied", stdout=""
        ),
    )
    with pytest.raises(RuntimeError, match="measurement failed"):
        neural.Resources(tmp_path, tmp_path).check()


def test_every_kwb_module_imports_when_torch_and_scipy_are_unavailable():
    child("optional_imports")


def test_quarterly_fits_ignore_later_labels_and_are_reused_independently_of_query_order():
    child("quarters")


def test_training_loss_and_scalers_weight_dates_equally_when_station_counts_differ():
    child("date_balance")

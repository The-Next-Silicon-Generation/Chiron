import numpy as np

from vitals_forecaster import Config, N_VITALS
from vitals_forecaster.predictor import clip_forecast
from vitals_forecaster.synthetic import demo_scenario, generate_dataset
from vitals_forecaster.training import WindowDataset, ffill, split_subjects


def test_ffill_handles_leading_and_inner_nans():
    x = np.array([[np.nan, 1], [2, np.nan], [np.nan, np.nan], [5, 3]], dtype=float)
    y = ffill(x)
    assert y.tolist() == [[2, 1], [2, 1], [2, 1], [5, 3]]


def test_split_is_by_subject_and_disjoint():
    s = generate_dataset(20, T=800, seed=3)
    tr, va, te = split_subjects(s, seed=0)
    ids = lambda xs: {id(x) for x in xs}
    assert len(tr) + len(va) + len(te) == 20
    assert not (ids(tr) & ids(va)) and not (ids(tr) & ids(te)) and not (ids(va) & ids(te))


def test_window_dataset_shapes_and_clean_targets():
    cfg = Config()
    ds = WindowDataset(generate_dataset(3, T=900, seed=1), cfg, stride=50)
    x, y = ds[0]
    assert x.shape == (cfg.W, N_VITALS) and y.shape == (cfg.H, N_VITALS)
    assert not np.isnan(x.numpy()).any()


def test_demo_scenarios_shape_and_case4_spike():
    for c in (1, 2, 3, 4):
        s = demo_scenario(c, T=1000, onset=600)
        assert s.observed.shape == (1000, N_VITALS)
    assert demo_scenario(4, T=1000, onset=600).observed[600, 0] == 190.0
    assert demo_scenario(2, T=1500, onset=600).clean[-1, 0] > demo_scenario(1, T=1500).clean[-1, 0] + 15


def test_forecast_clipped_to_physical_limits():
    fc = np.full((5, N_VITALS, 3), 101.0)
    assert clip_forecast(fc)[:, 1].max() == 100.0

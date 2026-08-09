from scripts.desktop_a06r2_frame_gate_probe import missed_vsync_count, percentile


def test_nearest_rank_percentile_uses_ceil_rank():
    assert percentile([1, 2, 3, 4], 0.95) == 4


def test_linear_percentile_is_retained_separately():
    assert percentile([1, 2, 3, 4], 0.5, linear=True) == 2.5


def test_missed_vsync_count_tolerates_single_refresh_jitter():
    assert missed_vsync_count(16.9, 16.8) == 0
    assert missed_vsync_count(33.6, 16.8) == 1
    assert missed_vsync_count(50.4, 16.8) == 2

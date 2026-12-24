import numpy as np
import pytest

from api.request_features import EXTENDED_COLUMNS
from ml.compare_max_latency import MAX, RATIO, transform


def test_peak_shape_is_independent_of_peak_scale():
    x = np.ones((2, len(EXTENDED_COLUMNS)))
    for j, name in enumerate(EXTENDED_COLUMNS):
        if name.startswith(MAX):
            x[1, j] *= 7
    original = x.copy()
    shape, columns = transform(x, "peak_shape")
    assert shape.shape == (2, 45) and RATIO not in columns
    np.testing.assert_allclose(shape[0], shape[1])
    reduced, columns = transform(x, "without_peak")
    assert reduced.shape == (2, 40) and not any(k.startswith(MAX) for k in columns)
    np.testing.assert_array_equal(original, x)


def test_peak_shape_preserves_relative_variation():
    x = np.ones((1, len(EXTENDED_COLUMNS)))
    x[0, EXTENDED_COLUMNS.index(RATIO)] = 4
    x[0, EXTENDED_COLUMNS.index(MAX + "max")] = 6
    values, names = transform(x, "peak_shape")
    assert values[0, names.index(MAX + "max")] == 1.5
    x[0, EXTENDED_COLUMNS.index(RATIO)] = 0
    with pytest.raises(ValueError):
        transform(x, "peak_shape")

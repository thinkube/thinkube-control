# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""A model's weights are counted at the size of their quantization. The GPU memory limit refuses a pod
memory past its booking, so an estimate that is too small stops the model."""

import pytest

from app.services import llm_lifecycle


@pytest.fixture
def lifecycle():
    return llm_lifecycle.LLMLifecycleManager()


@pytest.mark.parametrize("quantization, gb", [
    ("FP32", 2.32), ("F32", 2.32), ("BF16", 1.16), (None, 1.16), ("FP8", 0.58), ("NVFP4", 0.29),
    ("W4A16", 0.29), ("Q4_K_M", 0.3248), ("Q8_0", 0.58), ("PQ2_0", 0.145),
])
def test_the_weights_of_a_model_of_0_58_billion_weights(lifecycle, quantization, gb):
    assert lifecycle._estimate_weight_gb(0.58, quantization) == pytest.approx(gb)


def test_a_quantization_the_gateway_has_no_size_for_is_named(lifecycle):
    with pytest.raises(ValueError, match="'INT3'"):
        lifecycle._estimate_weight_gb(0.58, "INT3")

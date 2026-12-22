"""Regression checks for the pinned Publish Shorts Kokoro runtime."""

import torch


def test_torch_jit_script_is_available():
    assert callable(getattr(torch.jit, "script", None)), (
        f"PyTorch {torch.__version__} is missing torch.jit.script"
    )


def test_torch_cpu_runtime_can_script_a_small_module():
    class TinyModule(torch.nn.Module):
        def forward(self, value):
            return value + 1

    compiled = torch.jit.script(TinyModule())
    result = compiled(torch.tensor([1, 2]))
    assert result.tolist() == [2, 3]


def test_pinned_torch_runtime_is_cpu_build():
    assert "+cpu" in torch.__version__, torch.__version__

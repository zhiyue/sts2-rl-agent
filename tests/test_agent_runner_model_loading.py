"""Tests for model integrity verification and safe checkpoint loading."""

from __future__ import annotations

import builtins
import hashlib
import json
import sys
import types
from pathlib import Path
from typing import Any

import gymnasium as gym
import numpy as np
import pytest

from sts2_env.bridge import agent_runner
from sts2_env.bridge.model_io import (
    DEFAULT_SAFE_CONFIG_FILENAME,
    DEFAULT_SAFE_WEIGHTS_FILENAME,
    SAFE_CHECKPOINT_FORMAT,
    SAFE_CHECKPOINT_VERSION,
    SafeMaskablePPOPolicy,
    companion_sha256_path,
    compute_file_sha256,
    load_safe_checkpoint,
    read_sha256_file,
    save_safe_checkpoint,
    write_sha256_file,
)


def _install_fake_sb3_contrib(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_on_import: bool = False,
) -> dict[str, Any]:
    """Install a fake ``sb3_contrib`` module or block its import."""
    calls: dict[str, Any] = {"loaded_paths": [], "import_attempted": False}

    if fail_on_import:
        monkeypatch.delitem(sys.modules, "sb3_contrib", raising=False)
        monkeypatch.delitem(sys.modules, "sb3_contrib.common.maskable.policies", raising=False)
        real_import = builtins.__import__

        def blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "sb3_contrib" or name.startswith("sb3_contrib."):
                calls["import_attempted"] = True
                raise ImportError("sb3_contrib not installed (blocked by test)")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", blocked_import)
        return calls

    sentinel_model = object()
    calls["sentinel_model"] = sentinel_model

    class FakeMaskablePPO:
        @staticmethod
        def load(path: str) -> Any:
            calls["loaded_paths"].append(path)
            return sentinel_model

    fake_module = types.ModuleType("sb3_contrib")
    fake_module.MaskablePPO = FakeMaskablePPO  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sb3_contrib", fake_module)
    return calls


# ----------------------------------------------------------------
# SHA-256 integrity checks in agent_runner.load_model
# ----------------------------------------------------------------


def test_load_model_rejects_missing_file_before_importing_sb3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_sb3_contrib(monkeypatch, fail_on_import=True)
    missing_path = tmp_path / "does_not_exist.zip"

    with pytest.raises(FileNotFoundError):
        agent_runner.load_model(str(missing_path))

    assert calls["import_attempted"] is False


def test_load_model_rejects_missing_sha256_before_importing_sb3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_sb3_contrib(monkeypatch, fail_on_import=True)
    model_file = tmp_path / "combat_ppo.zip"
    model_file.write_bytes(b"fake-zip-checkpoint-bytes")

    with pytest.raises(ValueError) as exc_info:
        agent_runner.load_model(str(model_file))

    assert calls["import_attempted"] is False
    message = str(exc_info.value)
    assert "--model-sha256" in message
    assert ".sha256" in message
    assert "--allow-untrusted-pickle" in message


def test_load_model_rejects_mismatched_cli_sha256_before_importing_sb3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_sb3_contrib(monkeypatch, fail_on_import=True)
    model_file = tmp_path / "combat_ppo.zip"
    model_file.write_bytes(b"fake-zip-checkpoint-bytes")

    with pytest.raises(ValueError, match="SHA-256 digest mismatch"):
        agent_runner.load_model(str(model_file), model_sha256="0" * 64)

    assert calls["import_attempted"] is False


def test_load_model_rejects_mismatched_companion_sha256_before_importing_sb3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_sb3_contrib(monkeypatch, fail_on_import=True)
    model_file = tmp_path / "combat_ppo.zip"
    model_file.write_bytes(b"original-bytes")
    write_sha256_file(model_file)

    # Tamper with the checkpoint after generating the digest
    model_file.write_bytes(b"tampered-bytes")

    with pytest.raises(ValueError, match="SHA-256 digest mismatch"):
        agent_runner.load_model(str(model_file))

    assert calls["import_attempted"] is False


def test_load_model_rejects_invalid_sha256_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_sb3_contrib(monkeypatch, fail_on_import=True)
    model_file = tmp_path / "combat_ppo.zip"
    model_file.write_bytes(b"checkpoint-bytes")

    with pytest.raises(ValueError, match="Invalid SHA-256 digest"):
        agent_runner.load_model(str(model_file), model_sha256="not-a-valid-hex-digest")

    assert calls["import_attempted"] is False


def test_load_model_accepts_matching_cli_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_sb3_contrib(monkeypatch)
    model_file = tmp_path / "combat_ppo.zip"
    model_file.write_bytes(b"trusted-checkpoint-bytes")
    expected_digest = hashlib.sha256(b"trusted-checkpoint-bytes").hexdigest().upper()

    model = agent_runner.load_model(str(model_file), model_sha256=expected_digest)

    assert model is calls["sentinel_model"]
    assert calls["loaded_paths"] == [str(model_file)]


def test_load_model_accepts_matching_companion_sha256_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_sb3_contrib(monkeypatch)
    model_file = tmp_path / "final_model.zip"
    model_file.write_bytes(b"trained-model-zip-content")
    sha256_path, digest = write_sha256_file(model_file)

    assert sha256_path == companion_sha256_path(model_file)
    assert read_sha256_file(sha256_path) == digest
    assert compute_file_sha256(model_file) == digest

    # Also verify SB3's extensionless path resolution (e.g. final_model -> final_model.zip)
    model = agent_runner.load_model(str(tmp_path / "final_model"))

    assert model is calls["sentinel_model"]
    assert calls["loaded_paths"] == [str(model_file)]


def test_load_model_accepts_bare_companion_sha256_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_sb3_contrib(monkeypatch)
    model_file = tmp_path / "bare_digest.zip"
    model_file.write_bytes(b"bare-digest-model")
    digest = hashlib.sha256(b"bare-digest-model").hexdigest()
    companion_sha256_path(model_file).write_text(f"{digest}\n", encoding="utf-8")

    model = agent_runner.load_model(str(model_file))

    assert model is calls["sentinel_model"]
    assert calls["loaded_paths"] == [str(model_file)]


def test_load_model_honors_allow_untrusted_pickle_only_when_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_sb3_contrib(monkeypatch)
    model_file = tmp_path / "unverified.zip"
    model_file.write_bytes(b"unverified-pickle-zip")

    # Default: rejected without calling MaskablePPO.load
    with pytest.raises(ValueError):
        agent_runner.load_model(str(model_file))
    assert calls["loaded_paths"] == []

    # Explicit opt-in: allowed
    model = agent_runner.load_model(str(model_file), allow_untrusted_pickle=True)
    assert model is calls["sentinel_model"]
    assert calls["loaded_paths"] == [str(model_file)]


def test_load_model_raises_import_error_after_valid_digest_when_sb3_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_sb3_contrib(monkeypatch, fail_on_import=True)
    model_file = tmp_path / "verified_but_no_sb3.zip"
    model_file.write_bytes(b"valid-zip-bytes")
    write_sha256_file(model_file)

    with pytest.raises(ImportError):
        agent_runner.load_model(str(model_file))

    assert calls["import_attempted"] is True


# ----------------------------------------------------------------
# CLI wiring in agent_runner.main
# ----------------------------------------------------------------


def test_main_forwards_integrity_cli_flags_to_run_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_run_agent(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(agent_runner, "run_agent", fake_run_agent)
    digest = "a" * 64
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent_runner",
            "--model-path",
            "models/combat_ppo.zip",
            "--model-sha256",
            digest,
            "--allow-untrusted-pickle",
        ],
    )

    agent_runner.main()

    assert captured["model_path"] == "models/combat_ppo.zip"
    assert captured["model_sha256"] == digest
    assert captured["allow_untrusted_pickle"] is True


def test_main_without_model_path_keeps_random_mode_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_run_agent(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(agent_runner, "run_agent", fake_run_agent)
    monkeypatch.setattr(sys, "argv", ["agent_runner"])

    agent_runner.main()

    assert captured["model_path"] is None
    assert captured["model_sha256"] is None
    assert captured["allow_untrusted_pickle"] is False


# ----------------------------------------------------------------
# Safe weight-only checkpoint format (safetensors + JSON)
# ----------------------------------------------------------------


def _install_fake_safe_runtime(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Install lightweight stub modules for ``safetensors.torch`` and ``sb3_contrib``."""
    state: dict[str, Any] = {"saved_tensors": None, "loaded_file": None, "policy_init": None}

    safetensors_pkg = types.ModuleType("safetensors")
    safetensors_torch = types.ModuleType("safetensors.torch")

    def fake_save_file(tensors: dict[str, Any], filename: str) -> None:
        state["saved_tensors"] = {k: np.asarray(v).tolist() for k, v in tensors.items()}
        Path(filename).write_text(json.dumps(state["saved_tensors"]), encoding="utf-8")

    def fake_load_file(filename: str, device: str = "cpu") -> dict[str, Any]:
        state["loaded_file"] = (filename, device)
        raw = json.loads(Path(filename).read_text(encoding="utf-8"))
        return {k: np.asarray(v, dtype=np.float32) for k, v in raw.items()}

    safetensors_torch.save_file = fake_save_file  # type: ignore[attr-defined]
    safetensors_torch.load_file = fake_load_file  # type: ignore[attr-defined]
    safetensors_pkg.torch = safetensors_torch  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "safetensors", safetensors_pkg)
    monkeypatch.setitem(sys.modules, "safetensors.torch", safetensors_torch)

    class FakeMaskableActorCriticPolicy:
        def __init__(
            self,
            observation_space: gym.Space[Any],
            action_space: gym.Space[Any],
            lr_schedule: Any,
            **kwargs: Any,
        ) -> None:
            state["policy_init"] = {
                "observation_space": observation_space,
                "action_space": action_space,
                "kwargs": kwargs,
            }
            self.loaded_state_dict: dict[str, Any] | None = None
            self.training_mode: bool | None = None

        def load_state_dict(self, state_dict: dict[str, Any], strict: bool = True) -> None:
            assert strict is True
            self.loaded_state_dict = state_dict

        def set_training_mode(self, mode: bool) -> None:
            self.training_mode = mode

        def predict(
            self,
            observation: Any,
            state: Any = None,
            episode_start: Any = None,
            deterministic: bool = False,
            action_masks: np.ndarray | None = None,
        ) -> tuple[np.ndarray, Any]:
            assert action_masks is not None
            valid = np.where(action_masks)[0]
            return np.asarray(valid[0]), None

    sb3_pkg = types.ModuleType("sb3_contrib")
    sb3_common = types.ModuleType("sb3_contrib.common")
    sb3_maskable = types.ModuleType("sb3_contrib.common.maskable")
    sb3_policies = types.ModuleType("sb3_contrib.common.maskable.policies")
    sb3_policies.MaskableActorCriticPolicy = FakeMaskableActorCriticPolicy  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "sb3_contrib", sb3_pkg)
    monkeypatch.setitem(sys.modules, "sb3_contrib.common", sb3_common)
    monkeypatch.setitem(sys.modules, "sb3_contrib.common.maskable", sb3_maskable)
    monkeypatch.setitem(sys.modules, "sb3_contrib.common.maskable.policies", sb3_policies)
    return state


def test_safe_checkpoint_save_and_load_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _install_fake_safe_runtime(monkeypatch)

    class DummyPolicy:
        def state_dict(self) -> dict[str, Any]:
            return {"mlp_extractor.policy_net.0.weight": np.array([[1.0, 2.0]], dtype=np.float32)}

    class DummyModel:
        policy = DummyPolicy()
        observation_space = gym.spaces.Box(low=-np.inf, high=np.inf, shape=(131,), dtype=np.float32)
        action_space = gym.spaces.Discrete(115)
        policy_kwargs = {"net_arch": {"pi": [256, 256], "vf": [256, 256]}}

    checkpoint_dir = save_safe_checkpoint(DummyModel(), tmp_path / "safe_model")
    assert (checkpoint_dir / DEFAULT_SAFE_WEIGHTS_FILENAME).is_file()
    assert (checkpoint_dir / DEFAULT_SAFE_CONFIG_FILENAME).is_file()
    assert companion_sha256_path(checkpoint_dir / DEFAULT_SAFE_WEIGHTS_FILENAME).is_file()

    # Load via agent_runner.load_model without allow_untrusted_pickle
    loaded = agent_runner.load_model(str(checkpoint_dir))
    assert isinstance(loaded, SafeMaskablePPOPolicy)
    assert loaded.observation_space.shape == (131,)
    assert loaded.action_space.n == 115
    assert runtime["policy_init"]["kwargs"] == {"net_arch": {"pi": [256, 256], "vf": [256, 256]}}
    assert loaded.policy.training_mode is False

    mask = np.zeros(115, dtype=bool)
    mask[7] = True
    action, _ = loaded.predict(np.zeros(131, dtype=np.float32), action_masks=mask, deterministic=True)
    assert int(action) == 7


def test_safe_checkpoint_rejects_tampered_weights_before_importing_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_sb3_contrib(monkeypatch, fail_on_import=True)
    safe_dir = tmp_path / "tampered_safe"
    safe_dir.mkdir()
    weights_path = safe_dir / DEFAULT_SAFE_WEIGHTS_FILENAME
    weights_path.write_bytes(b"original-safetensors-bytes")
    digest = compute_file_sha256(weights_path)
    (safe_dir / DEFAULT_SAFE_CONFIG_FILENAME).write_text(
        json.dumps(
            {
                "format": SAFE_CHECKPOINT_FORMAT,
                "format_version": SAFE_CHECKPOINT_VERSION,
                "algorithm": "MaskablePPO",
                "policy_name": "MlpPolicy",
                "observation_space": {"type": "Box", "shape": [4], "dtype": "float32", "low": -1.0, "high": 1.0},
                "action_space": {"type": "Discrete", "n": 2},
                "policy_kwargs": {},
                "weights_file": DEFAULT_SAFE_WEIGHTS_FILENAME,
                "weights_sha256": digest,
            }
        ),
        encoding="utf-8",
    )

    weights_path.write_bytes(b"tampered-safetensors-bytes")

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        agent_runner.load_model(str(safe_dir))

    assert calls["import_attempted"] is False


def test_safe_checkpoint_rejects_path_traversal_and_disallowed_kwargs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_sb3_contrib(monkeypatch, fail_on_import=True)

    traversal_dir = tmp_path / "traversal_safe"
    traversal_dir.mkdir()
    (traversal_dir / DEFAULT_SAFE_CONFIG_FILENAME).write_text(
        json.dumps({"weights_file": "../escape.safetensors"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Invalid 'weights_file'"):
        load_safe_checkpoint(traversal_dir)

    bad_kwargs_dir = tmp_path / "bad_kwargs_safe"
    bad_kwargs_dir.mkdir()
    weights_path = bad_kwargs_dir / DEFAULT_SAFE_WEIGHTS_FILENAME
    weights_path.write_bytes(b"weights")
    (bad_kwargs_dir / DEFAULT_SAFE_CONFIG_FILENAME).write_text(
        json.dumps(
            {
                "format": SAFE_CHECKPOINT_FORMAT,
                "format_version": SAFE_CHECKPOINT_VERSION,
                "algorithm": "MaskablePPO",
                "policy_name": "MlpPolicy",
                "observation_space": {"type": "Box", "shape": [4], "dtype": "float32", "low": -1.0, "high": 1.0},
                "action_space": {"type": "Discrete", "n": 2},
                "policy_kwargs": {"features_extractor_class": "os.system"},
                "weights_file": DEFAULT_SAFE_WEIGHTS_FILENAME,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Disallowed policy_kwargs key"):
        load_safe_checkpoint(bad_kwargs_dir)

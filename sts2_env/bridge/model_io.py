"""Model checkpoint integrity verification and safe weight-only I/O.

Provides:
1. SHA-256 digest generation and verification for Stable-Baselines3 ``.zip``
   checkpoints before pickle deserialization (``MaskablePPO.load``).
2. A safe weight-only checkpoint format using ``safetensors`` for policy
   weights and JSON for space/architecture metadata, enabling inference
   without ``cloudpickle`` or unrestricted ``torch.load``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import re
from pathlib import Path
from typing import Any

import gymnasium as gym
import numpy as np

logger = logging.getLogger(__name__)

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_CHECKPOINT_FORMAT = "sts2-safe-maskable-ppo"
SAFE_CHECKPOINT_VERSION = 1
DEFAULT_SAFE_WEIGHTS_FILENAME = "policy.safetensors"
DEFAULT_SAFE_CONFIG_FILENAME = "config.json"

ALLOWED_POLICY_NAMES = frozenset({"MlpPolicy"})
ALLOWED_POLICY_KWARG_KEYS = frozenset({
    "net_arch",
    "activation_fn",
    "ortho_init",
    "log_std_init",
    "normalize_images",
    "share_features_extractor",
})
ALLOWED_ACTIVATION_NAMES = frozenset({"tanh", "relu", "elu", "gelu", "silu"})


def resolve_checkpoint_path(model_path: str | Path) -> Path:
    """Resolve a model path, handling SB3's optional ``.zip`` extension.

    Raises:
        FileNotFoundError: If neither ``model_path`` nor ``<model_path>.zip`` exists.
    """
    path = Path(model_path)
    if path.exists():
        return path
    if path.suffix != ".zip":
        zip_candidate = Path(f"{path}.zip")
        if zip_candidate.exists():
            return zip_candidate
    raise FileNotFoundError(f"Model checkpoint not found: {path}")


def companion_sha256_path(file_path: str | Path) -> Path:
    """Return the companion ``.sha256`` digest path for ``file_path``."""
    return Path(f"{file_path}.sha256")


def normalize_sha256(digest: str) -> str:
    """Validate and normalize a SHA-256 hex digest string."""
    normalized = digest.strip().lower()
    if not SHA256_HEX_RE.match(normalized):
        raise ValueError(
            f"Invalid SHA-256 digest {digest!r}: expected 64 hexadecimal characters."
        )
    return normalized


def compute_file_sha256(file_path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute the lowercase hex SHA-256 digest of a file."""
    path = Path(file_path)
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def read_sha256_file(sha256_path: str | Path) -> str:
    """Read and validate a SHA-256 digest from a companion ``.sha256`` file.

    Supports both ``sha256sum`` output (``<digest>  <filename>``) and bare
    digest files containing only the hex digest.
    """
    path = Path(sha256_path)
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        token = stripped.split()[0]
        return normalize_sha256(token)
    raise ValueError(f"SHA-256 digest file is empty: {path}")


def write_sha256_file(file_path: str | Path) -> tuple[Path, str]:
    """Compute SHA-256 for ``file_path`` and write its companion ``.sha256`` file."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Cannot generate SHA-256 digest; file not found: {path}")
    digest = compute_file_sha256(path)
    sha256_path = companion_sha256_path(path)
    sha256_path.write_text(f"{digest}  {path.name}\n", encoding="utf-8")
    return sha256_path, digest


def verify_checkpoint_sha256(
    file_path: str | Path,
    expected_sha256: str | None = None,
    *,
    allow_untrusted_pickle: bool = False,
) -> str:
    """Verify the SHA-256 digest of a pickle-backed checkpoint file.

    Args:
        file_path: Path to the checkpoint file (e.g. ``.zip``).
        expected_sha256: Optional expected SHA-256 hex digest from CLI/caller.
        allow_untrusted_pickle: Explicit opt-in to bypass digest enforcement.

    Returns:
        The computed SHA-256 hex digest of ``file_path``.

    Raises:
        FileNotFoundError: If ``file_path`` does not exist.
        ValueError: If the digest is missing, malformed, or mismatched and
            ``allow_untrusted_pickle`` is False.
    """
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Model checkpoint file not found: {path}")

    actual_digest = compute_file_sha256(path)

    expected: str | None = None
    source_desc: str | None = None
    digest_error: ValueError | None = None

    if expected_sha256 is not None:
        try:
            expected = normalize_sha256(expected_sha256)
            source_desc = "--model-sha256"
        except ValueError as exc:
            digest_error = exc
    else:
        sidecar = companion_sha256_path(path)
        if sidecar.is_file():
            try:
                expected = read_sha256_file(sidecar)
                source_desc = str(sidecar)
            except ValueError as exc:
                digest_error = exc

    if digest_error is not None:
        if allow_untrusted_pickle:
            logger.warning(
                "Bypassing invalid SHA-256 metadata for %s because "
                "--allow-untrusted-pickle was explicitly set: %s",
                path,
                digest_error,
            )
            return actual_digest
        raise digest_error

    if expected is None:
        if allow_untrusted_pickle:
            logger.warning(
                "Loading unverified pickle checkpoint %s (sha256=%s) because "
                "--allow-untrusted-pickle was explicitly set.",
                path,
                actual_digest,
            )
            return actual_digest
        sidecar = companion_sha256_path(path)
        raise ValueError(
            f"Refusing to load unverified pickle checkpoint {path}: no SHA-256 "
            f"digest was provided and companion file {sidecar} does not exist. "
            f"Pass --model-sha256 {actual_digest}, generate a companion digest "
            f"file (e.g. `sha256sum {path} > {sidecar}`), export a safe "
            f"safetensors checkpoint, or pass --allow-untrusted-pickle if you "
            f"trust this local file."
        )

    if not hmac.compare_digest(actual_digest, expected):
        if allow_untrusted_pickle:
            logger.warning(
                "SHA-256 mismatch for %s (expected %s from %s, got %s), "
                "proceeding because --allow-untrusted-pickle was explicitly set.",
                path,
                expected,
                source_desc,
                actual_digest,
            )
            return actual_digest
        raise ValueError(
            f"SHA-256 digest mismatch for {path} (from {source_desc}): "
            f"expected {expected}, got {actual_digest}."
        )

    logger.info("Verified SHA-256 digest for %s (%s)", path, actual_digest)
    return actual_digest


# ----------------------------------------------------------------
# Safe weight-only checkpoint format (safetensors + JSON)
# ----------------------------------------------------------------


def is_safe_checkpoint_path(path: str | Path) -> bool:
    """Return True if ``path`` refers to a safe weight-only checkpoint."""
    resolved = Path(path)
    if resolved.is_dir():
        return True
    return resolved.suffix.lower() == ".safetensors"


def _resolve_safe_checkpoint_files(path: Path) -> tuple[Path, Path]:
    """Return ``(weights_path, config_path)`` for a safe checkpoint."""
    if path.is_dir():
        config_path = path / DEFAULT_SAFE_CONFIG_FILENAME
        if not config_path.is_file():
            raise ValueError(
                f"Safe checkpoint directory {path} is missing {DEFAULT_SAFE_CONFIG_FILENAME}."
            )
        config_preview = _load_json_object(config_path)
        weights_name = config_preview.get("weights_file", DEFAULT_SAFE_WEIGHTS_FILENAME)
        _validate_plain_filename(weights_name, field_name="weights_file")
        weights_path = path / weights_name
        if not weights_path.is_file():
            raise ValueError(
                f"Safe checkpoint directory {path} is missing weights file {weights_name!r}."
            )
        return weights_path, config_path

    if path.suffix.lower() == ".safetensors":
        if not path.is_file():
            raise FileNotFoundError(f"Safe checkpoint weights file not found: {path}")
        stem_config = path.with_suffix(".json")
        dir_config = path.parent / DEFAULT_SAFE_CONFIG_FILENAME
        if stem_config.is_file():
            return path, stem_config
        if dir_config.is_file():
            return path, dir_config
        raise ValueError(
            f"Safe checkpoint {path} requires a companion JSON config "
            f"({stem_config.name} or {DEFAULT_SAFE_CONFIG_FILENAME})."
        )

    raise ValueError(f"Unsupported safe checkpoint path: {path}")


def _validate_plain_filename(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value or Path(value).name != value or value in {".", ".."}:
        raise ValueError(f"Invalid {field_name!r} in safe checkpoint config: {value!r}")
    return value


def _load_json_object(config_path: Path) -> dict[str, Any]:
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to read safe checkpoint config {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Safe checkpoint config {config_path} must be a JSON object.")
    return data


def _encode_bound(value: np.ndarray) -> Any:
    """Encode a Gymnasium Box low/high bound into strict RFC-8259 JSON."""
    arr = np.asarray(value)
    if arr.size == 0:
        return []
    first = float(arr.flat[0])
    if np.all(arr == first) or (math.isnan(first) and np.all(np.isnan(arr))):
        return _encode_scalar_float(first)
    return [_encode_scalar_float(float(v)) for v in arr.flat]


def _encode_scalar_float(value: float) -> float | str:
    if math.isinf(value):
        return "-inf" if value < 0 else "inf"
    return value


def _decode_bound(encoded: Any, shape: tuple[int, ...], dtype: np.dtype[Any]) -> float | np.ndarray:
    if isinstance(encoded, (int, float, str)):
        return float(encoded)
    if isinstance(encoded, list):
        values = [float(item) for item in encoded]
        return np.asarray(values, dtype=dtype).reshape(shape)
    raise ValueError(f"Unsupported Box bound encoding: {encoded!r}")


def serialize_space(space: gym.Space[Any]) -> dict[str, Any]:
    """Serialize supported Gymnasium spaces to a JSON-safe dict."""
    if isinstance(space, gym.spaces.Box):
        return {
            "type": "Box",
            "shape": [int(dim) for dim in space.shape],
            "dtype": str(space.dtype),
            "low": _encode_bound(space.low),
            "high": _encode_bound(space.high),
        }
    if isinstance(space, gym.spaces.Discrete):
        return {
            "type": "Discrete",
            "n": int(space.n),
            "start": int(getattr(space, "start", 0)),
        }
    raise ValueError(
        f"Unsupported Gymnasium space for safe checkpoint export: {type(space).__name__}"
    )


def deserialize_space(spec: Any) -> gym.Space[Any]:
    """Reconstruct a supported Gymnasium space from a validated JSON dict."""
    if not isinstance(spec, dict):
        raise ValueError(f"Space specification must be a JSON object, got {type(spec).__name__}.")
    space_type = spec.get("type")
    if space_type == "Box":
        raw_shape = spec.get("shape")
        if not isinstance(raw_shape, list) or not all(isinstance(d, int) and d >= 0 for d in raw_shape):
            raise ValueError(f"Invalid Box shape: {raw_shape!r}")
        shape = tuple(raw_shape)
        dtype_name = spec.get("dtype", "float32")
        if not isinstance(dtype_name, str):
            raise ValueError(f"Invalid Box dtype: {dtype_name!r}")
        dtype = np.dtype(dtype_name)
        low = _decode_bound(spec.get("low", "-inf"), shape, dtype)
        high = _decode_bound(spec.get("high", "inf"), shape, dtype)
        return gym.spaces.Box(low=low, high=high, shape=shape, dtype=dtype)
    if space_type == "Discrete":
        n = spec.get("n")
        start = spec.get("start", 0)
        if not isinstance(n, int) or n <= 0:
            raise ValueError(f"Invalid Discrete space size n={n!r}")
        if not isinstance(start, int):
            raise ValueError(f"Invalid Discrete space start={start!r}")
        return gym.spaces.Discrete(n=n, start=start)
    raise ValueError(f"Unsupported space type in safe checkpoint config: {space_type!r}")


def _serialize_policy_kwargs(policy_kwargs: dict[str, Any] | None) -> dict[str, Any]:
    """Serialize allowlisted ``policy_kwargs`` to JSON-safe values."""
    if not policy_kwargs:
        return {}
    result: dict[str, Any] = {}
    for key, value in policy_kwargs.items():
        if key not in ALLOWED_POLICY_KWARG_KEYS:
            raise ValueError(
                f"Unsupported policy_kwargs key for safe checkpoint export: {key!r}"
            )
        if key == "activation_fn":
            act_name = getattr(value, "__name__", str(value)).lower()
            if act_name not in ALLOWED_ACTIVATION_NAMES:
                raise ValueError(
                    f"Unsupported activation_fn for safe checkpoint export: {value!r}"
                )
            result[key] = act_name
        else:
            result[key] = value
    return result


def _validate_policy_kwargs_spec(spec: Any) -> dict[str, Any]:
    """Validate JSON ``policy_kwargs`` before importing torch."""
    if spec is None:
        return {}
    if not isinstance(spec, dict):
        raise ValueError("policy_kwargs in safe checkpoint config must be a JSON object.")
    validated: dict[str, Any] = {}
    for key, value in spec.items():
        if key not in ALLOWED_POLICY_KWARG_KEYS:
            raise ValueError(
                f"Disallowed policy_kwargs key in safe checkpoint config: {key!r}"
            )
        if key == "activation_fn":
            if not isinstance(value, str) or value.lower() not in ALLOWED_ACTIVATION_NAMES:
                raise ValueError(
                    f"Disallowed activation_fn in safe checkpoint config: {value!r}"
                )
            validated[key] = value.lower()
        else:
            validated[key] = value
    return validated


def _resolve_activation_fn(name: str) -> Any:
    import torch.nn as nn

    mapping = {
        "tanh": nn.Tanh,
        "relu": nn.ReLU,
        "elu": nn.ELU,
        "gelu": nn.GELU,
        "silu": nn.SiLU,
    }
    if name not in mapping:
        raise ValueError(f"Disallowed activation_fn: {name!r}")
    return mapping[name]


def _validate_safe_config(config: dict[str, Any]) -> tuple[gym.Space[Any], gym.Space[Any], dict[str, Any]]:
    """Validate safe checkpoint config and return spaces + validated policy kwargs."""
    if config.get("format") != SAFE_CHECKPOINT_FORMAT:
        raise ValueError(
            f"Unsupported safe checkpoint format: {config.get('format')!r} "
            f"(expected {SAFE_CHECKPOINT_FORMAT!r})."
        )
    if config.get("format_version") != SAFE_CHECKPOINT_VERSION:
        raise ValueError(
            f"Unsupported safe checkpoint version: {config.get('format_version')!r} "
            f"(expected {SAFE_CHECKPOINT_VERSION})."
        )
    if config.get("algorithm") != "MaskablePPO":
        raise ValueError(
            f"Unsupported algorithm in safe checkpoint: {config.get('algorithm')!r}."
        )
    policy_name = config.get("policy_name", "MlpPolicy")
    if policy_name not in ALLOWED_POLICY_NAMES:
        raise ValueError(
            f"Unsupported policy_name in safe checkpoint: {policy_name!r}."
        )

    obs_space = deserialize_space(config.get("observation_space"))
    action_space = deserialize_space(config.get("action_space"))
    policy_kwargs = _validate_policy_kwargs_spec(config.get("policy_kwargs"))
    return obs_space, action_space, policy_kwargs


class SafeMaskablePPOPolicy:
    """Inference-only wrapper around a ``MaskableActorCriticPolicy`` loaded safely.

    Exposes the same ``predict(observation, ..., action_masks=...)`` interface
    used by ``sts2_env.bridge.agent_runner`` without invoking ``cloudpickle``
    or unrestricted ``torch.load``.
    """

    def __init__(
        self,
        policy: Any,
        observation_space: gym.Space[Any],
        action_space: gym.Space[Any],
    ) -> None:
        self.policy = policy
        self.observation_space = observation_space
        self.action_space = action_space

    def predict(
        self,
        observation: Any,
        state: Any = None,
        episode_start: Any = None,
        deterministic: bool = False,
        action_masks: np.ndarray | None = None,
    ) -> tuple[np.ndarray, Any]:
        return self.policy.predict(
            observation,
            state=state,
            episode_start=episode_start,
            deterministic=deterministic,
            action_masks=action_masks,
        )


def save_safe_checkpoint(model: Any, output_dir: str | Path) -> Path:
    """Export a ``MaskablePPO`` model to a safe weight-only checkpoint directory.

    Writes ``policy.safetensors`` (tensor weights only, no pickle),
    ``config.json`` (spaces, allowlisted hyperparameters, and weights SHA-256),
    and ``policy.safetensors.sha256``.
    """
    try:
        from safetensors.torch import save_file
    except ImportError:
        logger.error(
            "safetensors is required to export safe checkpoints. "
            "Install with: pip install safetensors"
        )
        raise

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    weights_path = out_dir / DEFAULT_SAFE_WEIGHTS_FILENAME
    raw_state_dict = model.policy.state_dict()
    tensors = {
        key: value.detach().cpu().contiguous() if hasattr(value, "detach") else value
        for key, value in raw_state_dict.items()
    }
    save_file(tensors, str(weights_path))
    _, weights_sha256 = write_sha256_file(weights_path)

    policy_kwargs = _serialize_policy_kwargs(getattr(model, "policy_kwargs", None))
    config = {
        "format": SAFE_CHECKPOINT_FORMAT,
        "format_version": SAFE_CHECKPOINT_VERSION,
        "algorithm": "MaskablePPO",
        "policy_name": "MlpPolicy",
        "observation_space": serialize_space(model.observation_space),
        "action_space": serialize_space(model.action_space),
        "policy_kwargs": policy_kwargs,
        "weights_file": DEFAULT_SAFE_WEIGHTS_FILENAME,
        "weights_sha256": weights_sha256,
    }
    config_path = out_dir / DEFAULT_SAFE_CONFIG_FILENAME
    config_path.write_text(
        json.dumps(config, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    logger.info("Exported safe checkpoint to %s (weights sha256=%s)", out_dir, weights_sha256)
    return out_dir


def load_safe_checkpoint(
    checkpoint_path: str | Path,
    expected_sha256: str | None = None,
    *,
    device: str = "cpu",
) -> SafeMaskablePPOPolicy:
    """Load a safe weight-only ``MaskablePPO`` checkpoint without pickle.

    Validates the JSON configuration and verifies the ``safetensors`` weights
    SHA-256 digest before importing ``safetensors`` or ``sb3_contrib``.
    """
    weights_path, config_path = _resolve_safe_checkpoint_files(Path(checkpoint_path))
    config = _load_json_object(config_path)
    obs_space, action_space, policy_kwargs = _validate_safe_config(config)

    actual_weights_sha256 = compute_file_sha256(weights_path)
    config_sha256 = config.get("weights_sha256")
    if config_sha256 is not None:
        normalized_config_sha256 = normalize_sha256(str(config_sha256))
        if not hmac.compare_digest(actual_weights_sha256, normalized_config_sha256):
            raise ValueError(
                f"SHA-256 mismatch for safe checkpoint weights {weights_path} "
                f"(from {config_path}): expected {normalized_config_sha256}, "
                f"got {actual_weights_sha256}."
            )

    if expected_sha256 is not None:
        normalized_expected = normalize_sha256(expected_sha256)
        if not hmac.compare_digest(actual_weights_sha256, normalized_expected):
            raise ValueError(
                f"SHA-256 mismatch for safe checkpoint weights {weights_path} "
                f"(from --model-sha256): expected {normalized_expected}, "
                f"got {actual_weights_sha256}."
            )

    try:
        from safetensors.torch import load_file
    except ImportError:
        logger.error(
            "safetensors is required to load safe checkpoints. "
            "Install with: pip install safetensors"
        )
        raise

    try:
        from sb3_contrib.common.maskable.policies import MaskableActorCriticPolicy
    except ImportError:
        logger.error(
            "sb3-contrib is required. Install with: pip install sb3-contrib"
        )
        raise

    resolved_kwargs = dict(policy_kwargs)
    if "activation_fn" in resolved_kwargs:
        resolved_kwargs["activation_fn"] = _resolve_activation_fn(
            resolved_kwargs["activation_fn"]
        )

    policy = MaskableActorCriticPolicy(
        observation_space=obs_space,
        action_space=action_space,
        lr_schedule=lambda _: 0.0,
        **resolved_kwargs,
    )
    state_dict = load_file(str(weights_path), device=device)
    policy.load_state_dict(state_dict, strict=True)
    if hasattr(policy, "set_training_mode"):
        policy.set_training_mode(False)
    elif hasattr(policy, "eval"):
        policy.eval()

    logger.info(
        "Loaded safe MaskablePPO checkpoint from %s (weights sha256=%s)",
        weights_path,
        actual_weights_sha256,
    )
    return SafeMaskablePPOPolicy(
        policy=policy,
        observation_space=obs_space,
        action_space=action_space,
    )

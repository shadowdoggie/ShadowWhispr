"""Persistent JSONL worker for local Parakeet v3 transcription.

Protocol (one JSON object per line):
  stdout: {"type":"ready","ready":true,...}
  stdin:  {"id":<value>,"audio_path":"C:\\path\\to\\recording.wav"}
  stdout: {"id":<value>,"text":"...","error":null}

Diagnostics go to stderr so stdout remains safe for machine-readable messages.
The worker reads audio directly from the supplied path and never saves a copy.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
import torch
from scipy.signal import resample_poly
from safetensors.torch import load_file
from transformers import (
    AutoConfig,
    AutoModelForTDT,
    AutoProcessor,
    GenerationConfig,
)


# The setup script downloads the pinned model revision into this plain folder
# of real files. Loading from a local directory involves no Hugging Face cache,
# no symlinks, and no network - the failure modes that broke installed apps.
MODEL_DIR = Path(__file__).resolve().parent.parent / "speech-model"
REQUIRED_MODEL_FILES = ("config.json", "model.safetensors", "processor_config.json", "tokenizer.json")


def emit(message: dict[str, Any]) -> None:
    """Write exactly one protocol message and make it immediately visible."""
    sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def load_audio(audio_path: Path, target_rate: int) -> np.ndarray:
    """Load an audio file as mono float32 and resample when necessary."""
    if not audio_path.is_file():
        raise FileNotFoundError(f"Audio file does not exist: {audio_path}")

    audio, sample_rate = sf.read(audio_path, dtype="float32", always_2d=True)
    if audio.shape[0] == 0:
        raise ValueError("Audio file is empty")

    # Average channels rather than silently using only the left channel.
    mono = audio.mean(axis=1, dtype=np.float32)
    del audio

    if sample_rate != target_rate:
        divisor = math.gcd(sample_rate, target_rate)
        mono = resample_poly(
            mono,
            up=target_rate // divisor,
            down=sample_rate // divisor,
        ).astype(np.float32, copy=False)

    return np.ascontiguousarray(mono, dtype=np.float32)


def decode_text(processor: Any, sequences: Any) -> str:
    """Normalize the processor's single-item decode result to plain text."""
    decoded = processor.decode(sequences, skip_special_tokens=True)
    if isinstance(decoded, (list, tuple)):
        decoded = decoded[0] if decoded else ""
    if not isinstance(decoded, str):
        decoded = str(decoded)
    return decoded.strip()


# A long recording makes PyTorch's CUDA caching allocator hold gigabytes of
# segments it freed but keeps for reuse, and nothing returns them to the driver
# while the process stays alive. Releasing everything after every short request
# would only make the next one re-allocate, so release only when the unused
# cache is clearly excessive: far above the few tens of MiB a dictation-sized
# request leaves behind, far below the multi-GB tail an 870 s recording
# produced.
GPU_CACHE_RELEASE_THRESHOLD_BYTES = 512 * 1024 * 1024


def release_cached_gpu_memory() -> None:
    """Return an excessive amount of unused CUDA memory to the driver.

    Only cached blocks the allocator is holding for reuse are dropped, so the
    loaded model and its weights stay resident. Failures are reported on stderr
    and never raised: this runs while a result or its error is being returned,
    and releasing memory must not replace that outcome.
    """
    try:
        if not torch.cuda.is_available():
            return
        unused = torch.cuda.memory_reserved() - torch.cuda.memory_allocated()
        if unused < GPU_CACHE_RELEASE_THRESHOLD_BYTES:
            return
        torch.cuda.empty_cache()
    except Exception as exc:
        print(f"GPU memory release failed: {exc}", file=sys.stderr, flush=True)


def transcribe(model: Any, processor: Any, audio_path: Path) -> str:
    target_rate = int(processor.feature_extractor.sampling_rate)
    inputs = None
    output = None
    waveform = None

    try:
        waveform = load_audio(audio_path, target_rate)
        inputs = processor(
            audio=waveform,
            sampling_rate=target_rate,
            return_tensors="pt",
        )
        inputs = inputs.to(device=model.device, dtype=model.dtype)

        with torch.inference_mode():
            output = model.generate(**inputs, return_dict_in_generate=True)

        return decode_text(processor, output.sequences)
    finally:
        # Do not keep the recording or its derived tensors between requests.
        if waveform is not None:
            waveform.fill(0)
        del waveform, inputs, output
        release_cached_gpu_memory()


def select_gpu() -> int:
    """Set the CUDA device before loading any model weights."""
    gpu_id = os.environ.get("SHADOWWHISPR_GPU_ID")
    if gpu_id is not None:
        wanted_id = gpu_id.strip().lower().removeprefix("gpu-")
        if wanted_id in ("", "auto"):
            return 0
        for index in range(torch.cuda.device_count()):
            properties = torch.cuda.get_device_properties(index)
            if str(getattr(properties, "uuid", "")).lower().removeprefix("gpu-") == wanted_id:
                torch.cuda.set_device(index)
                return index
        print(f"Saved GPU {gpu_id!r} is unavailable; using the default", file=sys.stderr, flush=True)
        return 0

    # Keep the older name override for callers without an in-app selection.
    wanted = os.environ.get("SHADOWWHISPR_GPU", "").strip().lower()
    if not wanted:
        return 0
    for index in range(torch.cuda.device_count()):
        if wanted in torch.cuda.get_device_name(index).lower():
            torch.cuda.set_device(index)
            return index
    print(f"SHADOWWHISPR_GPU={wanted!r} matches no GPU; using the default", file=sys.stderr, flush=True)
    return 0


def model_files_present() -> bool:
    return all((MODEL_DIR / name).is_file() for name in REQUIRED_MODEL_FILES)


def _materialize_meta_buffers(model: Any) -> None:
    """Give real values to buffers the meta-device skeleton left empty.

    A few buffers (the encoder's inverse frequencies) are computed from the
    config inside ``__init__`` instead of shipping in the checkpoint, so on
    the meta device they get a shape but no data. Every module that owns one
    ships the static helper that computes it; call that helper.
    """
    for module in model.modules():
        for name, buffer in list(module._buffers.items()):
            if buffer is None or buffer.device.type != "meta":
                continue
            recompute = getattr(
                module, "compute_default_relative_positional_parameters", None
            )
            if recompute is None:
                raise RuntimeError(
                    f"Buffer {name} has no data and "
                    f"{type(module).__name__} cannot recompute it"
                )
            module._buffers[name] = recompute(module.config).to(
                device="cuda", dtype=buffer.dtype
            )


def _build_model_on_gpu() -> Any:
    """Instantiate the TDT model directly on the GPU, one tensor at a time.

    ``from_pretrained`` builds the entire fp32 model in system RAM before it
    is handed to the GPU, and the process never gives that staging memory
    back: for this model it briefly adds several gigabytes to the worker.
    Instead, build an empty skeleton on the "meta" device (which allocates
    nothing), then stream each weight from the safetensors file straight onto
    the GPU as fp16, dropping each fp32 tensor as it is converted.
    """
    config = AutoConfig.from_pretrained(str(MODEL_DIR))
    # from_pretrained also picks up generation_config.json (the decoder's
    # start token and friends); without it generate() refuses to run.
    generation_config = GenerationConfig.from_pretrained(str(MODEL_DIR))
    with torch.device("meta"):
        model = AutoModelForTDT.from_config(config)
    model.generation_config = generation_config
    # Safetensors treats an unindexed "cuda" as cuda:0, even when PyTorch
    # has selected another device.
    device = f"cuda:{torch.cuda.current_device()}"
    state = load_file(str(MODEL_DIR / "model.safetensors"), device=device)
    weights: dict[str, torch.Tensor] = {}
    for name in list(state):
        weights[name] = state[name].to(torch.float16)
        state[name] = None  # release each fp32 tensor as it is converted
    missing, unexpected = model.load_state_dict(weights, strict=False, assign=True)
    model.tie_weights()
    if missing or unexpected:
        raise RuntimeError(
            "Model weights do not match the loader "
            f"(missing: {sorted(missing)[:5]}, unexpected: {sorted(unexpected)[:5]})"
        )
    _materialize_meta_buffers(model)
    # The skeleton lives on "meta" until weights are assigned onto it; a tensor
    # that never arrived would crash the first transcription, far from here.
    stray = [
        name
        for name, tensor in model.state_dict().items()
        if tensor.device.type != "cuda"
    ]
    stray += [
        f"{module_name}.{buffer_name}"
        for module_name, module in model.named_modules()
        for buffer_name, buffer in module._buffers.items()
        if buffer is not None and buffer.device.type != "cuda"
    ]
    if stray:
        raise RuntimeError(f"Model tensors never reached the GPU: {stray[:5]}")
    return model


def load_speech_stack() -> tuple[Any, Any]:
    """Load processor and model from the plain local model folder.

    Freshly written files can be briefly unreadable (e.g. an antivirus scanning
    a large download), so the load is retried before giving up.
    """
    last_error: Exception = RuntimeError("The speech model could not be loaded.")
    for attempt in range(3):
        if attempt:
            time.sleep(5)
        try:
            processor = AutoProcessor.from_pretrained(str(MODEL_DIR))
            model = _build_model_on_gpu()
            return processor, model
        except Exception as exc:
            last_error = exc
            print(
                f"Model load failed (attempt {attempt + 1}/3): {exc}",
                file=sys.stderr,
                flush=True,
            )
    raise last_error


def main() -> int:
    if not torch.cuda.is_available():
        # Setup cannot fix a missing GPU, so do not send the user back there.
        emit(
            {
                "type": "ready",
                "ready": False,
                "error": "An NVIDIA GPU with a working CUDA PyTorch install is required",
                "setup_required": False,
            }
        )
        return 1

    try:
        if not model_files_present():
            # setup_required makes the app reopen the one-time setup panel,
            # which re-downloads the model folder.
            emit(
                {
                    "type": "ready",
                    "ready": False,
                    "error": f"The speech model files are missing from {MODEL_DIR}.",
                    "setup_required": True,
                }
            )
            return 1

        # Select the CUDA device before loading any model weights or buffers.
        gpu_index = select_gpu()
        processor, model = load_speech_stack()
        model.eval()
    except Exception as exc:
        # A load failure with the files present usually means an interrupted
        # download left them corrupt; re-running setup overwrites them.
        emit(
            {
                "type": "ready",
                "ready": False,
                "error": str(exc),
                "setup_required": True,
            }
        )
        return 1

    emit(
        {
            "type": "ready",
            "ready": True,
            "model": str(MODEL_DIR),
            "device": torch.cuda.get_device_name(gpu_index),
            "error": None,
        }
    )

    for raw_line in sys.stdin:
        if not raw_line.strip():
            continue

        request_id: Any = None
        error: str | None = None

        try:
            request = json.loads(raw_line)
            if not isinstance(request, dict):
                raise ValueError("Request must be a JSON object")
            if "id" not in request:
                raise ValueError("Request is missing 'id'")
            request_id = request["id"]

            audio_path_value = request.get("audio_path")
            if not isinstance(audio_path_value, str) or not audio_path_value.strip():
                raise ValueError("Request is missing a valid 'audio_path'")

            text = transcribe(model, processor, Path(audio_path_value))
            emit({"id": request_id, "text": text, "error": None})
            continue
        except Exception as exc:
            print(f"Transcription failed: {exc}", file=sys.stderr, flush=True)
            error = str(exc)

        # The handler above has ended, so Python has already dropped the
        # exception and its traceback. A failing frame can hold GPU tensors of
        # its own (a bad input, an out-of-memory generate), and they only reach
        # the allocator's cache once that traceback dies - after transcribe's own
        # finally ran. Releasing here keeps the leftover of a failed request from
        # sitting in the cache until the next successful one.
        release_cached_gpu_memory()
        emit({"id": request_id, "text": "", "error": error})

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

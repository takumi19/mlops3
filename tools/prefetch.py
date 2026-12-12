"""Populate the shared Hugging Face cache before starting offline vLLM."""
import json
from pathlib import Path

from huggingface_hub import snapshot_download
from huggingface_hub.constants import HF_HUB_CACHE

settings = json.loads(Path("/settings.json").read_text())
model = settings["model"]
revision = settings["model_revision"]
cache = Path(HF_HUB_CACHE)
snapshot = cache / ("models--" + model.replace("/", "--")) / "snapshots" / revision
marker = cache / f"nimbus-{revision}.json"


def is_ready():
    if not marker.is_file():
        return False
    files = json.loads(marker.read_text())
    return bool(files) and all(
        (snapshot / name).is_file() and (snapshot / name).stat().st_size == size
        for name, size in files.items()
    )


if not is_ready():
    directory = Path(snapshot_download(
        repo_id=model, revision=revision, cache_dir=cache,
        allow_patterns=["*.json", "*.safetensors", "*.txt", "*.model", "*.jinja"],
    ))
    if not (directory / "config.json").is_file() or not any(directory.glob("*.safetensors")):
        raise SystemExit(f"Incomplete model snapshot: {directory}")
    files = {path.name: path.stat().st_size for path in directory.iterdir() if path.is_file()}
    temporary = marker.with_suffix(".tmp")
    temporary.write_text(json.dumps(files))
    temporary.replace(marker)
print(f"Ready: {model} at {revision}")

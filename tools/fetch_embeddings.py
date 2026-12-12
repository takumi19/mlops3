import json
import shutil
import sys
import urllib.request
from pathlib import Path

settings = json.loads(Path("config/settings.json").read_text())
destination = Path(sys.argv[1])
destination.mkdir(parents=True, exist_ok=True)
base = f"https://huggingface.co/{settings['embedding_repository']}/resolve/{settings['embedding_revision']}"
for name in ("model_optimized.onnx", "tokenizer.json"):
    partial = destination / (name + ".part")
    with urllib.request.urlopen(f"{base}/{name}", timeout=60) as response, partial.open("wb") as target:
        shutil.copyfileobj(response, target)
    partial.replace(destination / name)

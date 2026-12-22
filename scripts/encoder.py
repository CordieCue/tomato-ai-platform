"""Fetch the pinned, quantized MiniLM encoder for team-scoped FAQ lookups."""
from pathlib import Path
import os
from urllib.request import urlretrieve

REV = "751bff37182d3f1213fa05d7196b954e230abad9"
ROOT = Path(os.getenv("TOMATO_ENCODER_DIR", ".runtime/encoder"))
if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    for name in ("tokenizer.json", "onnx/model_quantized.onnx"):
        target = ROOT / Path(name).name
        urlretrieve(f"https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/{REV}/{name}", str(target) + ".part")
        Path(str(target) + ".part").replace(target)

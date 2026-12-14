"""
Phase 0b: can Jev's image + Box questions ground an element on a page (find WHERE it is)?

Sends one screenshot to TypeSafe's System One API with a `box` question ("where is X")
plus a `noul` presence check, and prints the normalized box, its confidence, and pixel
coordinates. This is the reference for a future Comex tool (screenshot -> Box -> click xy).

The key is read from .env (TYPESAFE_API_KEY) and is never printed or saved.

    .venv/bin/python benchmarks/jev_vision_probe.py --image current_page.png --ask "the search button"
    .venv/bin/python benchmarks/jev_vision_probe.py --image seats.png --ask "the seat marked A1" --model jev-1.14.0
"""

import argparse
import base64
import io
import json
import os
import sys
import time
import uuid
from pathlib import Path

import requests
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent.parent
URL = "https://api.typesafe.ai/v1/systemone"
IMAGE_HEADER = {"TypeSafe-Danger-Zone-Images": "true"}
MAX_SIDE = 1568
MIN_SIDE = 280


def load_key() -> str:
    key = os.environ.get("TYPESAFE_API_KEY")
    if key:
        return key
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("TYPESAFE_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    sys.exit("TYPESAFE_API_KEY not found (environment or .env)")


def prepare_image(path: str) -> tuple[str, int, int]:
    with Image.open(path) as original:
        img = ImageOps.exif_transpose(original)
        img = img.convert("RGB")
        img.thumbnail((MAX_SIDE, MAX_SIDE))
        if min(img.size) < MIN_SIDE:
            scale = MIN_SIDE / min(img.size)
            img = img.resize((round(img.width * scale), round(img.height * scale)))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=90)
        return base64.b64encode(buf.getvalue()).decode("ascii"), img.width, img.height


def ask(key: str, model: str, data_b64: str, question: str) -> dict:
    ref = str(uuid.uuid4())
    presence = str(uuid.uuid4())
    body = {
        "model": model,
        "state": {"photo": ref},
        "assets": {ref: {"type": "image", "format": "jpg", "data_base64": data_b64}},
        "questions": {
            "present": {"type": "noul", "instructions": f"Is {question} visible in `photo`?"},
            "target": {"type": "box", "instructions": f"{question} in `photo`"},
        },
    }
    resp = requests.post(
        URL,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", **IMAGE_HEADER},
        json=body,
        timeout=60,
    )
    if resp.status_code != 200:
        sys.exit(f"HTTP {resp.status_code}: {resp.text[:400]}")
    return resp.json()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True, help="path to a PNG/JPG screenshot")
    ap.add_argument("--ask", required=True, help="what to locate, e.g. 'the Add to Cart button'")
    ap.add_argument("--model", default="jev-preview", help="jev-preview (1.14) or jev-1.14.0")
    args = ap.parse_args()

    key = load_key()
    data_b64, width, height = prepare_image(args.image)

    t0 = time.monotonic()
    out = ask(key, args.model, data_b64, args.ask)
    elapsed_ms = round((time.monotonic() - t0) * 1000)

    answers = out.get("answers", {})
    box = (answers.get("target") or {}).get("box") or {}
    conf = (answers.get("target") or {}).get("confidence")
    present = (answers.get("present") or {}).get("probability")

    px = None
    if all(k in box for k in ("left", "top", "right", "bottom")):
        left = round(box["left"] * width)
        top = round(box["top"] * height)
        right = round(box["right"] * width)
        bottom = round(box["bottom"] * height)
        px = {"x1": left, "y1": top, "x2": right, "y2": bottom,
              "center_x": (left + right) // 2, "center_y": (top + bottom) // 2}

    print(json.dumps({
        "image": args.image,
        "image_px": {"width": width, "height": height},
        "model": out.get("model", args.model),
        "ask": args.ask,
        "present_probability": present,
        "box_normalized": box or None,
        "confidence": conf,
        "box_pixels": px,
        "usage": out.get("usage"),
        "latency_ms": elapsed_ms,
    }, indent=2))


if __name__ == "__main__":
    main()

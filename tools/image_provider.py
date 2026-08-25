#!/usr/bin/env python3
"""OpenAI image generation/editing helper for video assets.

This is intentionally small: agents call this script instead of writing raw API
calls. It saves outputs locally and emits one RESULT JSON line.
"""

import argparse
import base64
from contextlib import ExitStack
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv
from openai import OpenAI
import requests


DEFAULT_MODEL = "gpt-image-2"
ATLAS_DEFAULT_MODEL = "openai/gpt-image-2/text-to-image"
ATLAS_API_BASE = "https://api.atlascloud.ai/api/v1"
ATLAS_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


def emit(payload):
    print("RESULT: " + json.dumps(payload), flush=True)


def output_dir():
    out = Path.cwd() / "output_images"
    out.mkdir(parents=True, exist_ok=True)
    return out


def save_b64_image(b64_data, prefix="image", output_format="png"):
    ext = "jpg" if output_format == "jpeg" else output_format
    path = output_dir() / f"{prefix}_{int(time.time())}.{ext}"
    path.write_bytes(base64.b64decode(b64_data))
    return path


def require_openai_key():
    load_dotenv()
    if not os.getenv("OPENAI_API_KEY"):
        emit({"status": "failed", "error": "OPENAI_API_KEY missing in .env", "provider": "openai"})
        sys.exit(2)


def require_atlas_key():
    load_dotenv()
    api_key = os.getenv("ATLASCLOUD_API_KEY")
    if not api_key:
        emit({"status": "failed", "error": "ATLASCLOUD_API_KEY missing in .env", "provider": "atlas"})
        sys.exit(2)
    return api_key


def optional_kwargs(**kwargs):
    return {key: value for key, value in kwargs.items() if value is not None}


def first_image_b64(result):
    item = result.data[0]
    b64_data = getattr(item, "b64_json", None)
    if not b64_data:
        emit({"status": "failed", "error": "No b64_json returned by image API", "provider": "openai"})
        sys.exit(1)
    return b64_data


def atlas_payload(data):
    if data.get("code") not in (None, 0, 200):
        raise RuntimeError(data.get("message") or data.get("msg") or "Atlas Cloud API error")
    payload = data.get("data", data)
    if not isinstance(payload, dict):
        raise RuntimeError("Atlas Cloud returned an unexpected response")
    return payload


def atlas_prediction(api_key, prediction_id, retries=2):
    url = f"{ATLAS_API_BASE}/model/prediction/{quote(prediction_id, safe='')}"
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    for attempt in range(retries + 1):
        try:
            response = requests.get(url, headers=headers, timeout=60)
            if response.status_code in ATLAS_RETRYABLE_STATUS and attempt < retries:
                time.sleep(2 ** attempt)
                continue
            response.raise_for_status()
            return atlas_payload(response.json())
        except (requests.ConnectionError, requests.Timeout):
            if attempt == retries:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError("Atlas Cloud prediction polling failed")


def atlas_output_url(prediction):
    outputs = prediction.get("outputs")
    if isinstance(outputs, list):
        return next((value for value in outputs if isinstance(value, str) and value), None)
    output = prediction.get("output")
    return output if isinstance(output, str) and output else None


def generate_atlas(args):
    api_key = require_atlas_key()
    model = args.model or ATLAS_DEFAULT_MODEL
    if model != ATLAS_DEFAULT_MODEL:
        emit({
            "status": "failed",
            "error": f"Atlas Cloud currently supports --model {ATLAS_DEFAULT_MODEL}",
            "provider": "atlas",
        })
        sys.exit(2)
    if args.output_format not in ("png", "jpeg"):
        emit({"status": "failed", "error": "Atlas Cloud supports png or jpeg output", "provider": "atlas"})
        sys.exit(2)
    if args.poll_interval <= 0 or args.timeout <= 0:
        emit({
            "status": "failed",
            "error": "--poll-interval and --timeout must be greater than zero",
            "provider": "atlas",
        })
        sys.exit(2)
    if args.background is not None or args.output_compression is not None:
        emit({
            "status": "failed",
            "error": "Atlas Cloud does not support --background or --output-compression for this model",
            "provider": "atlas",
        })
        sys.exit(2)

    payload = {
        "model": model,
        "prompt": args.prompt,
        "size": args.size,
        "quality": args.quality,
        "output_format": args.output_format,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    try:
        print(f"[image_provider] Generating image with Atlas Cloud {model}: {args.prompt[:120]}", file=sys.stderr)
        # A generation POST may be billable, so it is intentionally never retried.
        response = requests.post(
            f"{ATLAS_API_BASE}/model/generateImage",
            headers=headers,
            json=payload,
            timeout=60,
        )
        response.raise_for_status()
        prediction = atlas_payload(response.json())
        prediction_id = prediction.get("id")
        if not isinstance(prediction_id, str) or not prediction_id:
            raise RuntimeError("Atlas Cloud response did not include a prediction id")

        deadline = time.monotonic() + args.timeout
        while True:
            status = str(prediction.get("status") or "").lower()
            if status in {"completed", "succeeded"}:
                image_url = atlas_output_url(prediction)
                if not image_url or not image_url.startswith("https://"):
                    raise RuntimeError("Atlas Cloud completed without an HTTPS output URL")
                image_response = requests.get(image_url, timeout=120)
                image_response.raise_for_status()
                extension = "jpg" if args.output_format == "jpeg" else "png"
                path = output_dir() / f"atlas_image_{int(time.time())}.{extension}"
                path.write_bytes(image_response.content)
                emit({
                    "status": "succeeded",
                    "provider": "atlas",
                    "model": model,
                    "prompt": args.prompt,
                    "size": args.size,
                    "quality": args.quality,
                    "output_format": args.output_format,
                    "local_path": str(path),
                })
                return
            if status in {"failed", "canceled", "cancelled"}:
                raise RuntimeError(prediction.get("error") or prediction.get("message") or status)
            if time.monotonic() >= deadline:
                raise RuntimeError("Atlas Cloud generation timed out while polling")
            time.sleep(args.poll_interval)
            prediction = atlas_prediction(api_key, prediction_id)
    except (requests.RequestException, ValueError, RuntimeError) as exc:
        emit({"status": "failed", "error": str(exc), "provider": "atlas", "model": model})
        sys.exit(1)


def generate(args):
    if args.provider == "atlas":
        generate_atlas(args)
        return
    require_openai_key()
    client = OpenAI()
    model = args.model or DEFAULT_MODEL
    try:
        print(f"[image_provider] Generating image with {model}: {args.prompt[:120]}", file=sys.stderr)
        result = client.images.generate(**optional_kwargs(
            model=model,
            prompt=args.prompt,
            size=args.size,
            quality=args.quality,
            background=args.background,
            output_format=args.output_format,
            output_compression=args.output_compression,
        ))
        b64_data = first_image_b64(result)
        path = save_b64_image(b64_data, "openai_image", args.output_format or "png")
        emit({
            "status": "succeeded",
            "provider": "openai",
            "model": model,
            "prompt": args.prompt,
            "size": args.size,
            "quality": args.quality,
            "output_format": args.output_format or "png",
            "local_path": str(path),
        })
    except Exception as exc:
        emit({"status": "failed", "error": str(exc), "provider": "openai", "model": model})
        sys.exit(1)


def edit(args):
    require_openai_key()
    client = OpenAI()
    try:
        with ExitStack() as stack:
            images = []
            for ref in args.reference_image:
                path = Path(ref).expanduser()
                if not path.exists():
                    emit({"status": "failed", "error": f"reference image not found: {ref}", "provider": "openai"})
                    sys.exit(2)
                images.append(stack.enter_context(path.open("rb")))

            mask = None
            if args.mask:
                mask_path = Path(args.mask).expanduser()
                if not mask_path.exists():
                    emit({"status": "failed", "error": f"mask not found: {args.mask}", "provider": "openai"})
                    sys.exit(2)
                mask = stack.enter_context(mask_path.open("rb"))

            print(
                f"[image_provider] Editing {len(images)} reference image(s) with {args.model}: "
                f"{args.prompt[:120]}",
                file=sys.stderr,
            )
            result = client.images.edit(**optional_kwargs(
                model=args.model,
                image=images if len(images) > 1 else images[0],
                mask=mask,
                prompt=args.prompt,
                size=args.size,
                quality=args.quality,
                background=args.background,
                input_fidelity=args.input_fidelity,
                output_format=args.output_format,
                output_compression=args.output_compression,
            ))

        b64_data = first_image_b64(result)
        path = save_b64_image(b64_data, "openai_edit", args.output_format or "png")
        emit({
            "status": "succeeded",
            "provider": "openai",
            "operation": "edit",
            "model": args.model,
            "prompt": args.prompt,
            "size": args.size,
            "quality": args.quality,
            "input_fidelity": args.input_fidelity,
            "reference_images": args.reference_image,
            "output_format": args.output_format or "png",
            "local_path": str(path),
        })
    except Exception as exc:
        emit({"status": "failed", "error": str(exc), "provider": "openai", "model": args.model})
        sys.exit(1)


def build_parser():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate")
    gen.add_argument("--prompt", required=True)
    gen.add_argument("--provider", default="openai", choices=["openai", "atlas"])
    gen.add_argument("--size", default="1024x1024")
    gen.add_argument("--model", default=None)
    gen.add_argument("--quality", default="high")
    gen.add_argument("--background", default=None)
    gen.add_argument("--output-format", default="png", choices=["png", "jpeg", "webp"])
    gen.add_argument("--output-compression", type=int, default=None)
    gen.add_argument("--poll-interval", type=float, default=5.0)
    gen.add_argument("--timeout", type=float, default=600.0)
    gen.set_defaults(func=generate)

    edit_cmd = sub.add_parser("edit")
    edit_cmd.add_argument("--reference-image", action="append", required=True, help="Local path. Repeat up to the provider limit.")
    edit_cmd.add_argument("--mask", default=None, help="Optional local mask path.")
    edit_cmd.add_argument("--prompt", required=True)
    edit_cmd.add_argument("--size", default="1024x1024")
    edit_cmd.add_argument("--model", default=DEFAULT_MODEL)
    edit_cmd.add_argument("--quality", default="high")
    edit_cmd.add_argument("--input-fidelity", default=None)
    edit_cmd.add_argument("--background", default=None)
    edit_cmd.add_argument("--output-format", default="png", choices=["png", "jpeg", "webp"])
    edit_cmd.add_argument("--output-compression", type=int, default=None)
    edit_cmd.set_defaults(func=edit)

    return parser


def main():
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

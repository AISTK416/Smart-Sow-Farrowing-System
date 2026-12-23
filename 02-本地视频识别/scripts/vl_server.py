#!/usr/bin/env python3
"""OpenAI-compatible /v1/chat/completions server backed by Qwen3-VL via transformers.

Target: Jetson Orin (EC5500), 16GB unified memory, JetPack 6.0 / torch 2.4 / transformers 4.57.
Constraints honoured here:
  * single model instance, bf16, one request at a time (global lock)
  * SDPA attention (no FlashAttention build on this box)
  * the model dir was exported by transformers 5.x, so config/processor need small shims
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import torch
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from PIL import Image
from pydantic import BaseModel
from transformers import AutoProcessor, Qwen3VLConfig, Qwen3VLForConditionalGeneration

args: argparse.Namespace
model = None
processor = None
model_lock = threading.Lock()
boot_time = time.time()
img_pad_id: Optional[int] = None
build_strategy: Optional[str] = None


# ---------------------------------------------------------------- model loading
def patched_config(path: str) -> Qwen3VLConfig:
    """transformers 5.x 用 rope_parameters，4.57 只认 rope_scaling，做一次字段迁移。"""
    with open(os.path.join(path, "config.json"), encoding="utf-8") as f:
        raw = json.load(f)
    for sub in ("text_config", "vision_config"):
        cfg = raw.get(sub)
        if isinstance(cfg, dict) and "rope_parameters" in cfg:
            rp = cfg.pop("rope_parameters") or {}
            cfg["rope_scaling"] = {
                "rope_type": rp.get("rope_type", "default"),
                "mrope_section": rp.get("mrope_section", [24, 20, 20]),
                "mrope_interleaved": rp.get("mrope_interleaved", True),
            }
            cfg.setdefault("rope_theta", rp.get("rope_theta", 5000000.0))
    return Qwen3VLConfig.from_dict(raw)


def load_model() -> None:
    global model, processor, img_pad_id
    t0 = time.time()
    print(f"[load] processor <- {args.model_path}", flush=True)
    processor = AutoProcessor.from_pretrained(
        args.model_path, trust_remote_code=True, extra_special_tokens={}
    )
    img_pad_id = processor.tokenizer.convert_tokens_to_ids("<|image_pad|>")
    print(f"[load] image_pad_id={img_pad_id}", flush=True)

    cfg = patched_config(args.model_path)
    dtype = {"bfloat16": torch.bfloat16, "float16": torch.float16, "float32": torch.float32}[args.dtype]
    print(f"[load] model (dtype={args.dtype})", flush=True)
    model = Qwen3VLForConditionalGeneration.from_pretrained(
        args.model_path, config=cfg, torch_dtype=dtype,
        low_cpu_mem_usage=True, attn_implementation="sdpa", trust_remote_code=True,
    ).to("cuda")
    model.eval()
    print(f"[load] ready in {time.time() - t0:.1f}s", flush=True)


# ------------------------------------------------------------ input preparation
def decode_image(url: str) -> Image.Image:
    if url.startswith("data:"):
        return Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))).convert("RGB")
    raise ValueError("only data: URIs are supported")


def _count_image_pads(inputs) -> int:
    ids = inputs["input_ids"]
    return int((ids == img_pad_id).sum())


def _try_inline(convo, images, enable_thinking):
    convo2 = []
    it = iter(images)
    for msg in convo:
        parts = []
        for p in msg["content"]:
            if p["type"] == "image":
                parts.append({"type": "image", "image": next(it)})
            else:
                parts.append(p)
        convo2.append({"role": msg["role"], "content": parts})
    kw = dict(add_generation_prompt=True, tokenize=True, return_dict=True, return_tensors="pt")
    try:
        return processor.apply_chat_template(convo2, enable_thinking=enable_thinking, **kw)
    except TypeError:
        return processor.apply_chat_template(convo2, **kw)


def _try_placeholder(convo, images, enable_thinking):
    kw = dict(add_generation_prompt=True, tokenize=True, return_dict=True,
              return_tensors="pt", images=images)
    try:
        return processor.apply_chat_template(convo, enable_thinking=enable_thinking, **kw)
    except TypeError:
        return processor.apply_chat_template(convo, **kw)


def _try_manual(convo, images, enable_thinking):
    text = "".join(p.get("text", "") for m in convo for p in m["content"] if p["type"] == "text")
    prompt = ("<|im_start|>user\n<|vision_start|><|image_pad|><|vision_end|>"
              f"{text}<|im_end|>\n<|im_start|>assistant\n")
    return processor(text=[prompt], images=images, return_tensors="pt")


STRATEGIES: List[Tuple[str, Any]] = [
    ("inline_image", _try_inline),
    ("manual_prompt", _try_manual),
    ("placeholder+images_kw", _try_placeholder),
]


def build_inputs(convo, images, enable_thinking=False):
    global build_strategy
    order = STRATEGIES
    if build_strategy:
        order = sorted(STRATEGIES, key=lambda s: s[0] != build_strategy)
    errors = []
    for name, fn in order:
        try:
            inputs = fn(convo, images, enable_thinking)
            n_pad = _count_image_pads(inputs) if img_pad_id is not None else 1
            if images and n_pad <= 0:
                raise ValueError(f"no image_pad tokens produced (n_pad={n_pad})")
            build_strategy = name
            return inputs, name, errors
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:120]}")
    raise RuntimeError("all input strategies failed | " + " | ".join(errors))


# ---------------------------------------------------------------------- schema
class ChatRequest(BaseModel):
    model: Optional[str] = None
    messages: List[Dict[str, Any]]
    max_tokens: Optional[int] = None
    max_completion_tokens: Optional[int] = None
    temperature: Optional[float] = 0.0
    stream: Optional[bool] = False
    chat_template_kwargs: Optional[Dict[str, Any]] = None
    extra_body: Optional[Dict[str, Any]] = None


def messages_to_convo(messages) -> Tuple[List[Dict[str, Any]], List[Image.Image]]:
    images: List[Image.Image] = []
    convo: List[Dict[str, Any]] = []
    for msg in messages:
        parts: List[Dict[str, Any]] = []
        content = msg.get("content")
        if isinstance(content, str):
            parts.append({"type": "text", "text": content})
        elif isinstance(content, list):
            for p in content:
                t = p.get("type")
                if t == "image_url":
                    url = (p.get("image_url") or {}).get("url", "")
                    if url:
                        images.append(decode_image(url))
                        parts.append({"type": "image"})
                elif t == "text":
                    parts.append({"type": "text", "text": p.get("text", "")})
        convo.append({"role": msg.get("role", "user"),
                      "content": parts or [{"type": "text", "text": ""}]})
    return convo, images


def generate(convo, images, enable_thinking, max_new):
    inputs, strategy, _ = build_inputs(convo, images, enable_thinking)
    inputs = {k: (v.to("cuda") if hasattr(v, "to") else v) for k, v in inputs.items()}
    n_in = int(inputs["input_ids"].shape[1])
    with torch.inference_mode():
        out = model.generate(**inputs, max_new_tokens=max_new, do_sample=False)
    text = processor.tokenizer.decode(out[0][n_in:], skip_special_tokens=True).strip()
    return text, n_in, int(out.shape[1] - n_in), strategy


# ------------------------------------------------------------------------ app
app = FastAPI(title="qwen3vl-openai-compat", version="1.1")


@app.get("/healthz")
def healthz():
    return {"ok": model is not None, "model": args.model_path,
            "dtype": args.dtype, "strategy": build_strategy,
            "uptime_s": round(time.time() - boot_time, 1)}


@app.get("/v1/models")
def list_models():
    return {"object": "list",
            "data": [{"id": args.served_name, "object": "model",
                      "created": int(boot_time), "owned_by": "local"}]}


@app.post("/v1/chat/completions")
def chat_completions(req: ChatRequest):
    if model is None:
        return JSONResponse(status_code=503, content={"error": {"message": "model not loaded"}})
    if req.stream:
        return JSONResponse(status_code=400,
                            content={"error": {"message": "stream=true is not supported"}})

    tpl = dict(req.chat_template_kwargs or {})
    if isinstance(req.extra_body, dict) and isinstance(req.extra_body.get("chat_template_kwargs"), dict):
        tpl.update(req.extra_body["chat_template_kwargs"])
    enable_thinking = bool(tpl.get("enable_thinking", False))

    max_new = req.max_tokens or req.max_completion_tokens or args.max_new_tokens
    max_new = max(16, min(int(max_new), args.max_new_tokens_cap))

    convo, images = messages_to_convo(req.messages)
    t0 = time.time()
    try:
        with model_lock:
            text, n_in, n_out, strategy = generate(convo, images, enable_thinking, max_new)
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500,
                            content={"error": {"message": f"{type(e).__name__}: {e}"}})
    latency = time.time() - t0

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": req.model or args.served_name,
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": n_in, "completion_tokens": n_out,
                  "total_tokens": n_in + n_out},
        "latency_s": round(latency, 3),
        "input_strategy": strategy,
    }


@app.get("/selftest")
def selftest(image: Optional[str] = None, max_tokens: int = 160):
    """直接用本地图片走完整链路，用于部署自检。"""
    if model is None:
        return JSONResponse(status_code=503, content={"ok": False, "error": "model not loaded"})
    path = image or args.selftest_image
    if not path or not os.path.isfile(path):
        return JSONResponse(status_code=400, content={"ok": False, "error": f"no such image: {path}"})
    sys.path.insert(0, "/home/edge/qwen3vl/qwen3vl_stream")
    try:
        from prompts import FARROWING_PROMPT as prompt
    except Exception:
        prompt = "只输出纯JSON：{\"stage\":\"\",\"piglet_count\":0,\"dystocia\":false,\"crushed_piglet\":false}"
    img = Image.open(path).convert("RGB")
    convo = [{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": prompt}]}]
    t0 = time.time()
    try:
        with model_lock:
            text, n_in, n_out, strategy = generate(convo, [img], False, max_tokens)
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"ok": False, "error": f"{type(e).__name__}: {e}"})
    return {"ok": True, "image": path, "latency_s": round(time.time() - t0, 2),
            "prompt_tokens": n_in, "completion_tokens": n_out,
            "strategy": strategy, "text": text}


def main() -> None:
    global args
    p = argparse.ArgumentParser()
    p.add_argument("--model-path", default="/home/edge/project/qwen3-vl-2b-instruct")
    p.add_argument("--served-name", default="qwen3vl-2b")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--dtype", default="bfloat16", choices=["bfloat16", "float16", "float32"])
    p.add_argument("--max-new-tokens", type=int, default=160)
    p.add_argument("--max-new-tokens-cap", type=int, default=512)
    p.add_argument("--selftest-image", default="/home/edge/qwen3vl/outputs/prelabel/images/000001.jpg")
    args = p.parse_args()

    load_model()
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", workers=1)


if __name__ == "__main__":
    main()

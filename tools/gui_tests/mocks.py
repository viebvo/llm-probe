"""Mock model servers for the GUI regression: no real endpoint is needed.

  ollama  - Ollama look-alike with a curated model list (sizes, quantizations, capabilities)
  vllm    - vLLM look-alike: one model, max_model_len 32768 (num_ctx is read-only there)
  stream  - OpenAI-compatible server that streams fast, long answers (live output, batch tests)
"""
from __future__ import annotations

import asyncio
import json
import random
import threading

from aiohttp import web

OLLAMA_MODELS = {  # name -> (parameter size, quantization, capabilities)
    "qwen2.5:7b": ("7.62B", "Q4_K_M", ["completion", "tools"]),
    "qwen3-vl:8b": ("8.77B", "Q4_K_M", ["completion", "vision", "tools", "thinking"]),
    "gpt-oss:20b": ("20.9B", "MXFP4", ["completion", "tools", "thinking"]),
    "deepseek-r1:14b": ("14.8B", "Q4_K_M", ["completion", "thinking"]),
    "llama3.2:3b": ("3.21B", "Q4_K_M", ["completion", "tools"]),
    "gemma3:12b": ("12.2B", "Q4_K_M", ["completion", "vision"]),
    "smollm:135m": ("134.52M", "Q4_0", ["completion"]),
    "nomic-embed-text:latest": ("137M", "F16", ["embedding"]),
}
WORDS = "the quick brown fox jumps over a lazy dog while thinking about numbers, trees and long sentences".split()


def ollama_app(state: dict | None = None) -> web.Application:
    """state (shared with the test, see Mocks.ollama): "loaded" {name: num_ctx} = what /api/ps lists; "sticky" = models
    that ignore keep_alive 0 (busy for someone else); "vram" = GPU bytes (None: everything fits); a loaded model needs
    BASE bytes plus KV bytes per context token."""
    state = state if state is not None else {}
    state.setdefault("loaded", {}); state.setdefault("sticky", set()); state.setdefault("vram", None)
    BASE, KV = 4_000_000_000, 50_000

    async def models(_): return web.json_response({"data": [{"id": m} for m in sorted(OLLAMA_MODELS)]})

    async def show(r):
        body = await r.json()
        size, quant, caps = OLLAMA_MODELS.get(body.get("model", ""), ("", "", []))
        return web.json_response({"details": {"parameter_size": size, "quantization_level": quant, "family": "x", "format": "gguf"},
                                  "capabilities": caps, "model_info": {}})

    async def ps(_):
        out = []
        for name, ctx in state["loaded"].items():
            size = BASE + KV * ctx
            vram = size if state["vram"] is None else min(size, state["vram"])
            out.append({"name": name, "model": name, "size": size, "size_vram": vram, "context_length": ctx, "digest": "d-" + name})
        return web.json_response({"models": out})

    async def generate(r):  # load (with options.num_ctx) or unload (keep_alive 0) only - the tests send no prompt
        body = await r.json()
        name = body.get("model", "")
        if body.get("keep_alive") == 0:
            if name not in state["sticky"]:
                state["loaded"].pop(name, None)
        else:
            state["loaded"][name] = int((body.get("options") or {}).get("num_ctx") or 4096)
        return web.json_response({"model": name, "response": "", "done": True})

    async def chat(r):  # native /api/chat for the loop stop test only: the thinking repeats one token up to num_predict
        body = await r.json()
        n = int((body.get("options") or {}).get("num_predict") or 100)
        resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
        await resp.prepare(r)
        try:
            for i in range(n):
                await resp.write((json.dumps({"message": {"role": "assistant", "content": "", "thinking": "2 " if i > 20 else "hm "},
                                              "done": False}) + "\n").encode())
                if i % 50 == 0:
                    await asyncio.sleep(0)
            await resp.write((json.dumps({"message": {"role": "assistant", "content": "x"}, "done": True, "done_reason": "length",
                                          "eval_count": n, "prompt_eval_count": 10}) + "\n").encode())
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp

    app = web.Application()
    app.add_routes([web.get("/v1/models", models), web.post("/api/show", show), web.get("/api/ps", ps), web.post("/api/chat", chat),
                    web.post("/api/generate", generate)])
    return app


def vllm_app() -> web.Application:
    async def models(_): return web.json_response({"data": [{"id": "mock-vllm", "max_model_len": 32768}]})

    app = web.Application()
    app.add_routes([web.get("/v1/models", models)])
    return app


def stream_app(rate: float = 600.0, tokens: int = 3000, context: int | None = None) -> web.Application:
    """Streams words at `rate` per second, the first third as reasoning: `tokens` of them for the blog-article prompt (long generation, about
    five seconds), 150 for everything else; honours max_tokens (capability probes are short). context = the max_model_len it declares
    (None: none, like a plain OpenAI-compatible server)."""
    async def models(_): return web.json_response({"data": [{"id": "mock-fast"} | ({"max_model_len": context} if context else {})]})

    served = {"n": 0}  # counted for the extra-metrics test: /status and /metrics show it

    async def status(_): return web.json_response({"stats": {"hits": served["n"] * 3, "misses": 1}})

    async def prom(_): return web.Response(text=f"# HELP x\nmock_cache_usage{{engine=\"0\"}} 0.25\nmock_cache_usage{{engine=\"1\"}} 0.5\nmock_served_total {served['n']}\n")

    async def last(_): return web.json_response(served.get("last") or {})

    async def chat(r):
        body = await r.json()
        served["n"] += 1
        served["last"] = body
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(r)
        if rf := body.get("response_format"):  # structured output: the first class of the schema's enum, as JSON
            enum = rf.get("json_schema", {}).get("schema", {}).get("properties", {}).get("class", {}).get("enum") or ["x"]
            await resp.write(f"data: {json.dumps({'choices': [{'delta': {'content': json.dumps({'class': enum[0]})}}]})}\n\n".encode())
            done = {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 50, "completion_tokens": 6}}
            await resp.write(f"data: {json.dumps(done)}\n\n".encode() + b"data: [DONE]\n\n")
            return resp
        prompt = " ".join(str(m.get("content")) for m in body.get("messages", []))
        looped = "LOOP-TEST" in prompt  # the loop stop test: a broken model repeating one token until max_tokens
        n = min(tokens if "blog article" in prompt or looped else 150, body.get("max_tokens") or tokens)  # only these stream long
        loop = asyncio.get_running_loop()
        t = loop.time()
        try:
            for i in range(n):
                word = "2 " if looped and i > 20 else random.choice(WORDS) + (" " if i % 17 else "\n")
                key = "reasoning_content" if i < n // 3 else "content"
                await resp.write(f"data: {json.dumps({'choices': [{'delta': {key: word}}]})}\n\n".encode())
                t += 1 / rate
                await asyncio.sleep(max(0, t - loop.time()))
            # with a declared context the prompt tokens are realistic (about 4 characters each), so the context probes measure it
            used = max(1, len(prompt) // 4) if context else 50
            done = {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": used, "completion_tokens": n}}
            await resp.write(f"data: {json.dumps(done)}\n\n".encode() + b"data: [DONE]\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp

    app = web.Application()
    app.add_routes([web.get("/v1/models", models), web.post("/v1/chat/completions", chat),
                    web.get("/status", status), web.get("/metrics", prom), web.get("/last", last)])
    return app


class Mocks:
    """The three mock servers on free ports, served from a background thread."""

    def __init__(self, **stream_args) -> None:
        self.ports: dict[str, int] = {}
        self.ollama: dict = {}  # the Ollama mock's state (loaded models, sticky ones, VRAM): tests change it
        self._apps = {"ollama": ollama_app(self.ollama), "vllm": vllm_app(), "stream": stream_app(**stream_args)}
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def start(self) -> "Mocks":
        threading.Thread(target=self._run, daemon=True).start()
        self._ready.wait(15)
        return self

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        async def boot() -> None:
            for name, app in self._apps.items():
                runner = web.AppRunner(app)
                await runner.setup()
                site = web.TCPSite(runner, "127.0.0.1", 0)
                await site.start()
                self.ports[name] = site._server.sockets[0].getsockname()[1]
            self._ready.set()

        self._loop.run_until_complete(boot())
        self._loop.run_forever()

    def stop(self) -> None:
        if self._loop:
            self._loop.call_soon_threadsafe(self._loop.stop)

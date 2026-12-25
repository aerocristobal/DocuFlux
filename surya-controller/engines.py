"""Native (non-Docker) inference engines for Apple Silicon.

Docker on macOS cannot reach the Apple GPU, so the model server runs on the
host and this controller runs beside it. Each engine offers the same
state()/start()/stop() interface as main.DockerClient, so the reconcile policy
is shared. Selected with SURYA_ENGINE; see scripts/run-mac.sh.
"""
import base64
import json
import logging
import os
import re
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request

NATIVE_ENGINES = ("llamacpp", "omlx")
MODEL_ALIAS = "datalab-to/surya-ocr-2"

# Surya's own per-slot default (12288) equals its full-page output limit, which
# leaves no room for the page image.
CTX_PER_SLOT = 16384

ACCENT_IMAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "accent_check.png")
ACCENT_WORDS = ("café", "Zürich")
OCR_PROMPT = "OCR this block image to HTML."

log = logging.getLogger("surya-controller")


class EngineError(Exception):
    pass


class LlamaServerEngine:
    """Owns a llama-server child process (Metal on macOS)."""

    def __init__(self, model, mmproj, port=8011, parallel=8, binary="llama-server", log_path=None):
        self.model = model
        self.mmproj = mmproj
        self.port = port
        self.parallel = parallel
        self.binary = binary
        self.log_path = log_path or os.devnull
        self._proc = None

    def command(self):
        return [
            self.binary, "-m", self.model, "--mmproj", self.mmproj,
            "-ngl", "99",
            "--host", "127.0.0.1", "--port", str(self.port),
            "--parallel", str(self.parallel),
            "--ctx-size", str(self.parallel * CTX_PER_SLOT),
            # The prompt cache defaults to 8 GB and pages never repeat.
            "--cache-ram", "0",
            # Surya refuses a server that reports any other model name.
            "--alias", MODEL_ALIAS,
            "--jinja",
        ]

    def _port_in_use(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            return s.connect_ex(("127.0.0.1", self.port)) == 0

    def state(self):
        if self._proc is not None:
            code = self._proc.poll()
            if code is None:
                return "running"
            log.warning("llama-server exited with code %s; see %s", code, self.log_path)
            self._proc = None
        return "exited"

    def start(self):
        if self.state() == "running":
            return
        if self._port_in_use():
            raise EngineError(f"port {self.port} is already used by another process")
        try:
            with open(self.log_path, "ab") as out:
                # Own session: a terminal Ctrl-C reaches the controller only,
                # which then stops the server in order.
                self._proc = subprocess.Popen(
                    self.command(), stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            raise EngineError(f"could not start llama-server: {e}") from e

    def stop(self, grace_seconds=30):
        if self._proc is None:
            return
        self._proc.terminate()
        try:
            self._proc.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        self._proc = None


class OmlxEngine:
    """BETA, opt-in: loads and unloads one model in the user's own oMLX server.

    Never stops oMLX itself: it may be serving other models.
    """

    def __init__(self, base_url, api_key, model, timeout=120):
        self.base_url = base_url.rstrip("/").removesuffix("/v1")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def _request(self, method, path, payload=None):
        body = json.dumps(payload).encode() if payload is not None else (b"" if method == "POST" else None)
        req = urllib.request.Request(self.base_url + path, method=method, data=body, headers={
            "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, None
        except (OSError, ValueError) as e:
            raise EngineError(f"oMLX unreachable at {self.base_url}: {e}") from e

    def _model_path(self, verb):
        return f"/v1/models/{urllib.parse.quote(self.model, safe='')}/{verb}"

    def state(self):
        status, body = self._request("GET", "/v1/models/status")
        if status in (401, 403):
            raise EngineError("oMLX rejected OMLX_API_KEY")
        if status != 200:
            raise EngineError(f"oMLX model status failed: HTTP {status}")
        for m in (body or {}).get("models", []):
            if m.get("id") == self.model:
                return "running" if m.get("loaded") or m.get("is_loading") else "exited"
        raise EngineError(f"model {self.model!r} is not installed in oMLX")

    def start(self):
        status, _ = self._request("POST", self._model_path("load"))
        if status != 200:
            raise EngineError(f"oMLX could not load {self.model!r}: HTTP {status}")

    def stop(self, grace_seconds=30):
        status, _ = self._request("POST", self._model_path("unload"))
        if status not in (200, 202, 400):  # 400: already unloaded
            raise EngineError(f"oMLX could not unload {self.model!r}: HTTP {status}")

    def check_accents(self):
        """Raise EngineError unless the model reads accented text correctly.

        transformers >= 5.18 (bundled by oMLX 0.8.9) decodes this model's
        output with the wrong decoder: accents become U+FFFD and Marker can
        return an empty page that still reports success.
        """
        with open(ACCENT_IMAGE, "rb") as f:
            image = base64.b64encode(f.read()).decode()
        status, body = self._request("POST", "/v1/chat/completions", {
            "model": self.model, "max_tokens": 200, "temperature": 0,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image}"}},
                {"type": "text", "text": OCR_PROMPT}]}]})
        if status != 200:
            raise EngineError(f"oMLX test page failed: HTTP {status}")
        try:
            text = body["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as e:
            raise EngineError("oMLX test page returned an unexpected response") from e
        if not all(word in text for word in ACCENT_WORDS):
            raise EngineError(f"oMLX misreads accented characters (got {text!r})")


def _omlx(env):
    key = env.get("OMLX_API_KEY")
    if not key:
        raise EngineError("OMLX_API_KEY is not set")
    return OmlxEngine(env.get("OMLX_URL") or "http://127.0.0.1:8000", key,
                      env.get("OMLX_MODEL") or "surya-ocr-2")


def build_engine(name, env):
    if name == "omlx":
        return _omlx(env)
    if name == "llamacpp":
        return LlamaServerEngine(
            env["SURYA_GGUF_MODEL"], env["SURYA_GGUF_MMPROJ"],
            port=int(env.get("LLAMA_PORT") or 8011),
            parallel=int(env.get("SURYA_INFERENCE_PARALLEL") or 8),
            log_path=env.get("LLAMA_LOG"))
    raise EngineError(f"unknown SURYA_ENGINE {name!r}; expected one of {', '.join(NATIVE_ENGINES)}")


def resolve_engine(requested, env):
    """Turn llamacpp|auto|omlx into the engine to run.

    auto and omlx opt in to the oMLX beta and test it first. auto falls back to
    llama.cpp with a logged reason; an explicit omlx raises.
    """
    if requested == "llamacpp":
        return "llamacpp"
    if requested not in ("auto", "omlx"):
        raise EngineError(f"unknown SURYA_ENGINE {requested!r}; expected llamacpp, or auto or omlx (beta)")
    try:
        engine = _omlx(env)
        was_loaded = engine.state() == "running"
        engine.start()
        try:
            engine.check_accents()
        finally:
            if not was_loaded:
                engine.stop()
        log.warning("Using oMLX. Support for external inference servers is in beta.")
        return "omlx"
    except EngineError as e:
        if requested == "omlx":
            raise
        log.info("Not using oMLX (beta): %s. Using llama.cpp.", e)
        return "llamacpp"


def _output(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=True).stdout


def host_gpu_info():
    """marker:gpu_info fields for this Mac. The GPU shares system memory."""
    total = int(_output("sysctl", "-n", "hw.memsize"))
    vm = _output("vm_stat")
    page = int(re.search(r"page size of (\d+)", vm).group(1))
    free = sum(int(re.search(rf"Pages {kind}:\s+(\d+)", vm).group(1))
               for kind in ("free", "inactive", "speculative"))
    return {
        "status": "available",
        "model": _output("sysctl", "-n", "machdep.cpu.brand_string").strip(),
        "vram_total": round(total / 1e9, 2),
        "vram_available": round(free * page / 1e9, 2),
    }

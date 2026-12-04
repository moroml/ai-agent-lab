"""llama.cpp の llama-server を必要な時に起動する高速エンジン。

models.yaml のモデルに `serve:` を書くと、そのモデルは OpenAI 互換 (backend: openai) の
接続先として、初めて呼ばれた時にここが llama-server を起動する。

  qwen27_fast:
    backend: openai
    tag: qwen27_fast              # llama-server の --alias。/v1/models の id になる
    serve:
      gguf: C:/models/gguf/xxx.gguf   # または ollama: qwen3.8:27b (Ollama の blob を流用)
      ctx: 8192
      args: [-ngl, "99", --spec-type, draft-mtp, --spec-draft-n-max, "5"]

GPU は1枚なので llama-server は同時に1つだけ動かす。別の serve 設定が来たら、使用中の
要求が終わるのを待って入れ替える。起動前に Ollama のモデルを降ろし、Ollama のモデルを
使う時は llama-server を止める (VRAM 16GB に両方は載らない)。
一定時間使われなければ止めて、画像・動画・音楽の生成に VRAM を返す。

実測 (2026-12-05, RX 9070 XT, llama.cpp b12986 Vulkan, 生成 tok/s):
  gemma4:26b-a4b   Ollama 60.4 → 106.2
  qwen3.8:27b      Ollama 12.4 → 31.3 (MTP 投機デコード, ドラフト5)
ROCm 版の配布物はこの PC では GPU を認識しない (Available devices: none) ので Vulkan 版を使う。
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import subprocess
import time
from pathlib import Path

import httpx

DEFAULTS = {
    "exe": "C:/tools/llama-b12986/vulkan/llama-server.exe",
    "port": 8090,
    "threads": 8,               # Ryzen 7 9700X の物理コア数
    "idle_sec": 900,            # 最後の利用からこの秒数で止める (0 で止めない)
    "start_timeout": 300,
    "base_args": ["-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0", "--jinja", "--no-webui"],
    "ollama_base": "http://localhost:11434",
    "ollama_models": "C:/Users/PC_User/.ollama/models",
}
STATE_FILE = Path(__file__).resolve().parent / "runs" / "llama_engine.json"
LOG_DIR = Path(__file__).resolve().parent / "runs"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class EngineError(RuntimeError):
    pass


def settings(cfg: dict | None) -> dict:
    return {**DEFAULTS, **((cfg or {}).get("llama_engine") or {})}


def base_url(cfg: dict | None) -> str:
    return f"http://127.0.0.1:{settings(cfg)['port']}/v1"


def _ollama_blob(tag: str, s: dict) -> str | None:
    """Ollama のタグから本体 GGUF の blob パスを引く (manifest を直接読む。Ollama 停止中でも可)。"""
    name, _, ver = tag.partition(":")
    ver = ver or "latest"
    parts = name.split("/")
    if len(parts) == 1:
        parts = ["library", parts[0]]
    manifest = Path(s["ollama_models"]) / "manifests" / "registry.ollama.ai" / Path(*parts) / ver
    try:
        layers = json.loads(manifest.read_text(encoding="utf-8")).get("layers", [])
    except (OSError, ValueError):
        return None
    for layer in layers:
        if layer.get("mediaType") == "application/vnd.ollama.image.model":
            p = Path(s["ollama_models"]) / "blobs" / layer["digest"].replace(":", "-")
            return str(p) if p.exists() else None
    return None


def spec(cfg: dict | None, key: str, model: dict) -> dict | None:
    """models.yaml の serve 節を、起動に必要な値がそろった形にする。serve が無ければ None。"""
    serve = model.get("serve")
    if not serve:
        return None
    s = settings(cfg)
    gguf = serve.get("gguf") or (_ollama_blob(serve["ollama"], s) if serve.get("ollama") else None)
    alias = model.get("tag") or key
    args = [str(a) for a in (serve.get("args") or [])]
    cmd = [s["exe"], "-m", str(gguf or ""), "--host", "127.0.0.1", "--port", str(s["port"]),
           "--alias", alias, "-c", str(serve.get("ctx", model.get("num_ctx", 8192))),
           "-t", str(s["threads"]), *[str(a) for a in s["base_args"]], *args]
    if serve.get("mmproj"):
        cmd += ["--mmproj", str(serve["mmproj"])]
    sig = hashlib.sha256(json.dumps(cmd).encode()).hexdigest()[:16]
    return {"key": key, "alias": alias, "gguf": gguf, "cmd": cmd, "sig": sig,
            "port": s["port"], "start_timeout": s["start_timeout"], "idle_sec": s["idle_sec"],
            "ollama_base": s["ollama_base"]}


def available(sp: dict) -> tuple[bool, str]:
    if not Path(sp["cmd"][0]).exists():
        return False, "llama-server が見つかりません"
    if not sp.get("gguf") or not Path(sp["gguf"]).exists():
        return False, "not_installed"
    return True, "ok"


class _Engine:
    """llama-server 1プロセスの持ち主。要求は lease() で借り、入れ替えは貸出がゼロの時だけ行う。"""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.pid: int | None = None
        self.sig: str | None = None
        self.key: str | None = None
        self.active = 0
        self.ollama_active = 0   # Ollama のモデルを使っている要求の数 (この間は llama-server を起動しない)
        self.last_used = 0.0
        self._cond: asyncio.Condition | None = None
        self._loop = None
        self._idle_task: asyncio.Task | None = None

    def _c(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._cond is None or self._loop is not loop:
            self._cond, self._loop = asyncio.Condition(), loop
        return self._cond

    # ---------------------------------------------------------------- プロセス
    def _alive(self) -> bool:
        if self.proc is not None:
            return self.proc.poll() is None
        if self.pid:
            import psutil
            try:
                p = psutil.Process(self.pid)
                return p.is_running() and "llama-server" in p.name().lower()
            except psutil.Error:
                return False
        return False

    def _adopt(self) -> None:
        """アプリの再起動前に起動した llama-server が残っていれば、その情報を引き継ぐ。"""
        if self.pid or self.proc:
            return
        try:
            st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.pid, self.sig, self.key = st.get("pid"), st.get("sig"), st.get("key")
        if not self._alive():
            self.pid = self.sig = self.key = None

    def _save(self) -> None:
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(json.dumps({"pid": self.pid, "sig": self.sig, "key": self.key}),
                                  encoding="utf-8")
        except OSError:
            pass

    def _kill(self) -> None:
        if self.proc is not None:
            with contextlib.suppress(Exception):
                self.proc.kill()
                self.proc.wait(timeout=15)
        elif self.pid:
            import psutil
            with contextlib.suppress(psutil.Error):
                p = psutil.Process(self.pid)
                if "llama-server" in p.name().lower():
                    p.kill()
                    p.wait(timeout=15)
        self.proc = None
        self.pid = self.sig = self.key = None
        with contextlib.suppress(OSError):
            STATE_FILE.unlink()

    async def _health(self, port: int) -> bool:
        try:
            async with httpx.AsyncClient(timeout=2, trust_env=False) as c:
                r = await c.get(f"http://127.0.0.1:{port}/health")
                return r.status_code == 200
        except httpx.HTTPError:
            return False

    async def _start(self, sp: dict) -> None:
        ok, why = available(sp)
        if not ok:
            raise EngineError(f"{sp['key']}: {why} ({sp.get('gguf')})")
        await _unload_ollama(sp["ollama_base"])
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log = open(LOG_DIR / "llama-server.log", "wb")
        try:
            self.proc = subprocess.Popen(sp["cmd"], stdout=log, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        finally:
            log.close()
        self.pid, self.sig, self.key = self.proc.pid, sp["sig"], sp["key"]
        self._save()
        deadline = time.monotonic() + sp["start_timeout"]
        try:
            while time.monotonic() < deadline:
                if not self._alive():
                    tail = _log_tail()
                    raise EngineError(f"llama-server ({sp['key']}) が起動に失敗しました: {tail}")
                if await self._health(sp["port"]):
                    return
                await asyncio.sleep(0.5)
            raise EngineError(f"llama-server ({sp['key']}) が {sp['start_timeout']} 秒で応答しませんでした")
        except BaseException:
            # 失敗・時間切れに加え、要求の取り消し (CancelledError) でも VRAM を握ったまま残さない
            self._kill()
            raise

    # ---------------------------------------------------------------- 貸し出し
    @contextlib.asynccontextmanager
    async def lease(self, sp: dict):
        cond = self._c()
        async with cond:
            self._adopt()
            while not (self.sig == sp["sig"] and self._alive()):
                # 別のモデル (llama-server の別設定か Ollama) が使用中。終わるのを待ってから入れ替える
                if self.active or self.ollama_active:
                    await cond.wait()
                    continue
                await asyncio.to_thread(self._kill)   # 終了待ち (最大15秒) でイベントループを止めない
                await self._start(sp)
                self._ensure_idle_watch(sp["idle_sec"])
            self.active += 1
        try:
            yield
        finally:
            async with cond:
                self.active -= 1
                self.last_used = time.monotonic()
                cond.notify_all()

    @contextlib.asynccontextmanager
    async def ollama_lease(self):
        """Ollama のモデルを使う間の貸し出し。llama-server が動いていれば使用中の要求を待って止め、
        Ollama の生成中は llama-server を起動しない (VRAM 16GB に両方は載らない)。"""
        cond = self._c()
        async with cond:
            self._adopt()
            while self._alive():
                if self.active:
                    await cond.wait()
                    continue
                await asyncio.to_thread(self._kill)
                cond.notify_all()
            self.ollama_active += 1
        try:
            yield
        finally:
            async with cond:
                self.ollama_active -= 1
                cond.notify_all()

    async def stop(self, wait: bool = True) -> str | None:
        """止める (Ollama のモデルや画像生成に VRAM を返す)。使用中なら終わるまで待つ。"""
        cond = self._c()
        async with cond:
            self._adopt()
            if not self._alive():
                self._kill()
                return None
            while self.active and wait:
                await cond.wait()
            if self.active:
                return None
            key = self.key
            await asyncio.to_thread(self._kill)
            cond.notify_all()
            return key

    def running(self) -> str | None:
        self._adopt()
        return self.key if self._alive() else None

    def _ensure_idle_watch(self, idle_sec: int) -> None:
        if not idle_sec or (self._idle_task and not self._idle_task.done()):
            return

        async def watch():
            while self._alive():
                await asyncio.sleep(min(60, idle_sec))
                if not self.active and self.last_used and time.monotonic() - self.last_used > idle_sec:
                    await self.stop(wait=False)
        self._idle_task = asyncio.get_running_loop().create_task(watch())


ENGINE = _Engine()


def _log_tail(n: int = 600) -> str:
    try:
        data = (LOG_DIR / "llama-server.log").read_bytes()[-4000:].decode("utf-8", "replace")
    except OSError:
        return ""
    errs = [l for l in data.splitlines() if " E " in l or "error" in l.lower()]
    return ("\n".join(errs[-4:]) or data)[-n:]


async def _unload_ollama(base: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=20, trust_env=False) as c:
            ps = (await c.get(f"{base}/api/ps")).json().get("models", [])
            for m in ps:
                await c.post(f"{base}/api/generate", json={"model": m.get("name"), "keep_alive": 0})
    except (httpx.HTTPError, ValueError):
        pass


def lease(sp: dict):
    return ENGINE.lease(sp)


def ollama_lease():
    return ENGINE.ollama_lease()


async def stop(wait: bool = True) -> str | None:
    return await ENGINE.stop(wait)


def running() -> str | None:
    return ENGINE.running()

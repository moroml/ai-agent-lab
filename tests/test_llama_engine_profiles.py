"""llama_engine (llama-server の自動起動設定) と profiles (用途別の設定) のテスト。"""
import re

import llama_engine
import profiles
import router

CAT = {"profiles": {
    "code": {"label": "コード", "match": "コード|python", "model": ["a", "b"], "think": False},
    "vision": {"vision": True, "model": "v"},
    "reasoning": {"match": "証明|なぜ", "model": "r", "think": "low"},
    "quick": {"default": True, "model": "q"},
}}


def test_pick_by_match_and_default():
    assert profiles.pick(CAT, "Pythonで関数を書いて")[0] == "code"
    assert profiles.pick(CAT, "なぜ空は青い")[0] == "reasoning"
    assert profiles.pick(CAT, "こんにちは")[0] == "quick"


def test_pick_explicit_and_image():
    assert profiles.pick(CAT, "こんにちは", requested="reasoning")[0] == "reasoning"
    assert profiles.pick(CAT, "こんにちは", requested="auto")[0] == "quick"
    assert profiles.pick(CAT, "python", has_image=True)[0] == "vision"
    assert profiles.pick(CAT, "python", requested="unknown")[0] == "code"   # 知らない用途名は自動判定


def test_pick_without_profiles():
    assert profiles.pick({}, "なんでも") == (None, {})


def test_models_of():
    assert profiles.models_of({"model": "x"}) == ["x"]
    assert profiles.models_of({"model": ["x", "", "y"]}) == ["x", "y"]
    assert profiles.models_of({}) == []


def test_agent_intent():
    rx = re.compile
    args = (rx("コード"), rx("証明"), rx("徹底的"))
    assert profiles.agent_intent("code", "アプリ", *args) == "code"
    assert profiles.agent_intent("code", "徹底的に", *args) == "deep-code"
    assert profiles.agent_intent("orchestra", "徹底的に", *args) == "deep"
    assert profiles.agent_intent("orchestra", "コードの話", *args) == "code"
    assert profiles.agent_intent("orchestra", "証明して", *args) == "reasoning"
    assert profiles.agent_intent("orchestra", "旅行", *args) == "general"


def _cfg(tmp_path, **serve):
    gguf = tmp_path / "m.gguf"
    gguf.write_bytes(b"GGUF")
    exe = tmp_path / "llama-server.exe"
    exe.write_bytes(b"")
    return {"llama_engine": {"exe": str(exe), "port": 8099, "threads": 4},
            "models": {"fast": {"backend": "openai", "tag": "fast", "tools": True, "tier": "agent",
                                "serve": {"gguf": str(gguf), "ctx": 4096, "args": ["-ngl", 99], **serve}},
                       "olla": {"tag": "olla:1b", "tools": True, "tier": "agent"}},
            "categories": {"agent": {"profiles": {"code": {"model": ["missing", "fast"]}}}}}


def test_spec_builds_command(tmp_path):
    cfg = _cfg(tmp_path)
    sp = llama_engine.spec(cfg, "fast", cfg["models"]["fast"])
    cmd = sp["cmd"]
    assert cmd[0].endswith("llama-server.exe")
    assert cmd[cmd.index("--port") + 1] == "8099"
    assert cmd[cmd.index("--alias") + 1] == "fast"
    assert cmd[cmd.index("-c") + 1] == "4096"
    assert "-ngl" in cmd and "99" in cmd
    assert llama_engine.available(sp) == (True, "ok")
    # 設定が変われば署名も変わる (別設定のサーバーを使い回さない)
    cfg2 = _cfg(tmp_path, ctx=8192)
    assert llama_engine.spec(cfg2, "fast", cfg2["models"]["fast"])["sig"] != sp["sig"]


def test_spec_none_without_serve_and_missing_file(tmp_path):
    cfg = _cfg(tmp_path)
    assert llama_engine.spec(cfg, "olla", cfg["models"]["olla"]) is None
    cfg["models"]["fast"]["serve"]["gguf"] = str(tmp_path / "nothing.gguf")
    sp = llama_engine.spec(cfg, "fast", cfg["models"]["fast"])
    assert llama_engine.available(sp) == (False, "not_installed")


def test_resolve_points_to_engine(tmp_path):
    import llm
    cfg = _cfg(tmp_path)
    info = llm.resolve(cfg, "fast")
    assert info["base_url"] == "http://127.0.0.1:8099/v1"
    assert info["serve"]["alias"] == "fast"
    assert llm.resolve(cfg, "olla")["serve"] is None


def test_router_uses_agent_profile_and_serve_models(tmp_path):
    cfg = _cfg(tmp_path)
    # Ollama に無くても、GGUF があれば llama.cpp のモデルは使える
    assert router.usable(cfg, "fast", "code", installed=set())
    assert not router.usable(cfg, "olla", "code", installed=set())
    assert router.pick_model(cfg, "アプリを作って", "code", installed=set()) == "fast"


def test_ollama_blob_lookup(tmp_path):
    root = tmp_path / "ollama"
    man = root / "manifests" / "registry.ollama.ai" / "library" / "gem" / "26b"
    man.parent.mkdir(parents=True)
    blob = root / "blobs" / "sha256-abc"
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"x")
    man.write_text('{"layers":[{"mediaType":"application/vnd.ollama.image.projector","digest":"sha256:zzz"},'
                   '{"mediaType":"application/vnd.ollama.image.model","digest":"sha256:abc"}]}', encoding="utf-8")
    s = {**llama_engine.DEFAULTS, "ollama_models": str(root)}
    assert llama_engine._ollama_blob("gem:26b", s) == str(blob)
    assert llama_engine._ollama_blob("none:1", s) is None


def test_engine_waits_for_active_lease_before_swap(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(llama_engine, "STATE_FILE", tmp_path / "state.json")
    eng = llama_engine._Engine()
    events = []

    async def fake_start(sp):
        events.append(("start", sp["key"]))
        eng.pid, eng.sig, eng.key = 1, sp["sig"], sp["key"]

    def fake_kill():
        if eng.key:
            events.append(("kill", eng.key))
        eng.pid = eng.sig = eng.key = None

    monkeypatch.setattr(eng, "_start", fake_start)
    monkeypatch.setattr(eng, "_kill", fake_kill)
    monkeypatch.setattr(eng, "_alive", lambda: eng.pid is not None)
    monkeypatch.setattr(eng, "_ensure_idle_watch", lambda s: None)
    a = {"key": "a", "sig": "A", "idle_sec": 0}
    b = {"key": "b", "sig": "B", "idle_sec": 0}

    async def main():
        release = asyncio.Event()

        async def use_a():
            async with eng.lease(a):
                events.append(("using", "a"))
                await release.wait()
            events.append(("released", "a"))

        async def use_b():
            await asyncio.sleep(0.01)
            async with eng.lease(b):
                events.append(("using", "b"))

        t1 = asyncio.create_task(use_a())
        t2 = asyncio.create_task(use_b())
        await asyncio.sleep(0.05)
        assert ("start", "b") not in events   # a の使用中は入れ替えない
        release.set()
        await asyncio.gather(t1, t2)
        assert await eng.stop() == "b"
        assert eng.running() is None

    asyncio.run(main())
    assert events == [("start", "a"), ("using", "a"), ("released", "a"), ("kill", "a"),
                      ("start", "b"), ("using", "b"), ("kill", "b")]


def _fake_engine(monkeypatch, tmp_path, events, start_delay=0.0):
    import asyncio
    monkeypatch.setattr(llama_engine, "STATE_FILE", tmp_path / "state.json")
    eng = llama_engine._Engine()

    async def fake_start(sp):
        events.append(("start", sp["key"]))
        eng.pid, eng.sig, eng.key = 1, sp["sig"], sp["key"]
        await asyncio.sleep(start_delay)

    def fake_kill():
        if eng.key:
            events.append(("kill", eng.key))
        eng.pid = eng.sig = eng.key = None

    monkeypatch.setattr(eng, "_start", fake_start)
    monkeypatch.setattr(eng, "_kill", fake_kill)
    monkeypatch.setattr(eng, "_alive", lambda: eng.pid is not None)
    monkeypatch.setattr(eng, "_ensure_idle_watch", lambda s: None)
    return eng


def test_ollama_and_llama_exclude_each_other(monkeypatch, tmp_path):
    import asyncio
    events = []
    eng = _fake_engine(monkeypatch, tmp_path, events)
    a = {"key": "a", "sig": "A", "idle_sec": 0}

    async def main():
        async with eng.lease(a):
            pass
        release = asyncio.Event()

        async def use_ollama():
            async with eng.ollama_lease():
                events.append(("ollama", "using"))
                await release.wait()
            events.append(("ollama", "released"))

        async def use_llama():
            await asyncio.sleep(0.01)
            async with eng.lease(a):
                events.append(("using", "a"))

        t1 = asyncio.create_task(use_ollama())
        t2 = asyncio.create_task(use_llama())
        await asyncio.sleep(0.05)
        assert events.count(("start", "a")) == 1   # Ollama の生成中は llama-server を起こさない
        release.set()
        await asyncio.gather(t1, t2)

    asyncio.run(main())
    assert events == [("start", "a"), ("kill", "a"), ("ollama", "using"), ("ollama", "released"),
                      ("start", "a"), ("using", "a")]


def test_real_start_kills_process_when_cancelled(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(llama_engine, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(llama_engine, "LOG_DIR", tmp_path)
    eng = llama_engine._Engine()
    killed = []

    class FakeProc:
        pid = 4242

        def poll(self):
            return None

    monkeypatch.setattr(llama_engine.subprocess, "Popen", lambda *a, **k: FakeProc())
    monkeypatch.setattr(llama_engine, "available", lambda sp: (True, "ok"))

    async def no_unload(base):
        return None

    async def never_healthy(port):
        return False

    monkeypatch.setattr(llama_engine, "_unload_ollama", no_unload)
    monkeypatch.setattr(eng, "_health", never_healthy)
    monkeypatch.setattr(eng, "_kill", lambda: killed.append(True))
    sp = {"key": "a", "sig": "A", "cmd": ["x"], "port": 1, "start_timeout": 60, "ollama_base": "", "idle_sec": 0}

    async def main():
        task = asyncio.create_task(eng._start(sp))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(main())
    assert killed == [True]


def test_prefer_loaded_profile_model(monkeypatch):
    import asyncio
    import hub
    import llm
    cfg = {"models": {"a": {}, "b": {}}}

    async def usable(cfg, key, installed):
        return True, "ok"

    async def models():
        return []

    monkeypatch.setattr(llm, "model_usable", usable)
    monkeypatch.setattr(llm, "list_models", models)
    monkeypatch.setattr(llama_engine, "running", lambda: "b")
    assert asyncio.run(hub.pick_profile_model(cfg, {"model": ["a", "b"], "prefer_loaded": True})) == "b"
    assert asyncio.run(hub.pick_profile_model(cfg, {"model": ["a", "b"]})) == "a"
    monkeypatch.setattr(llama_engine, "running", lambda: "z")
    assert asyncio.run(hub.pick_profile_model(cfg, {"model": ["a", "b"], "prefer_loaded": True})) == "a"


def test_no_helper_model_that_swaps_engine():
    cfg = {"models": {"big": {"serve": {"gguf": "x"}}, "small": {"tag": "s:1"}, "olla": {"tag": "o:1"}},
           "orchestra_planner_model": "small", "cascade_fast_model": "small"}
    assert router.swaps_engine(cfg, "small", "big")
    assert not router.swaps_engine(cfg, "small", "olla")
    assert router.orchestra_planner(cfg, False, "big") is None
    assert router.orchestra_planner(cfg, False, "olla") == "small"
    assert router.maybe_cascade("direct", "big", cfg, False) == "direct"
    assert router.maybe_cascade("direct", "olla", cfg, False) == "cascade"

"""種類別ワークスペース (チャット / エージェント / 画像 / 動画 / 音楽) の API。

- チャット: 会話専用の軽い経路。Run を作らず、種類別の最適化値でストリーミングする
- 画像・動画: Local Gen Studio (LGS) を中継する。トークンはサーバー側だけで持つ
- 音楽: ACE-Step (music.py)。歌詞の下書きはチャットモデルで作る
- 音声: ローカルの TTS サーバー (speech.py)。声の見本の登録と生成の履歴
エージェントは既存の /run 系をそのまま使う。
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

import chat_agent
import gpu_switch
import llama_engine
import llm
import music
import openai_api
import profiles
import speech
import speech_batch
from orchestrator import refusal_model
from tools import WORKSPACE

router = APIRouter()
LGS_DEFAULT = "http://127.0.0.1:8787"
_token_cache: tuple[str, float] | None = None
_background: set = set()   # create_task の参照保持 (GC で途中終了させない)


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def require_local_or_key(request: Request) -> None:
    """ダッシュボード (このPC) からは素通し、それ以外は OpenAI 互換 API のキーを要求する。

    ブラウザ経由の他サイトからの要求も接続元はループバックになるため、Origin が付いていて
    自ホストと違えば拒否する (CSRF)。キー未設定のときは外部からの接続そのものを拒否する。
    """
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
        raise HTTPException(403, "別のサイトからの要求は受け付けません")
    host = request.client.host if request.client else ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if loopback:
        # DNS リバインディング対策: 攻撃者ドメインを 127.0.0.1 に向けると Origin と Host が
        # 一致したまま接続元がループバックになる。Host はローカルの名前だけ許す
        if urlsplit("//" + request.headers.get("host", "")).hostname not in LOCAL_HOSTS:
            raise HTTPException(403, "このPCからは 127.0.0.1 か localhost で開いてください")
        return
    if openai_api.is_tailnet(request):
        return
    if not openai_api.api_key():
        raise HTTPException(403, "このPC以外から使うには OpenAI 互換 API のキーを発行してください")
    openai_api._check_auth(request)


# 中継 (Tailscale Serve など) はループバックから届くので、これらが付いた要求はこのPC自身の画面とみなさない
PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded", "via",
                 "tailscale-user-login", "tailscale-user-name")


def is_pc_local(request: Request) -> bool:
    """このPCの画面から直接来た要求か。ループバック接続・Host がローカルの名前・中継の印が無いこと。
    コマンド実行の承認など、端末の持ち主だけに許す操作に使う (ログイン済みのスマホは含まない)。"""
    try:
        loopback = ipaddress.ip_address(request.client.host if request.client else "").is_loopback
    except ValueError:
        return False
    host = urlsplit("//" + request.headers.get("host", "")).hostname
    return loopback and host in LOCAL_HOSTS and not any(h in request.headers for h in PROXY_HEADERS)


def category_config(cfg: dict) -> dict:
    return cfg.get("categories") or {}


def _cat(cfg: dict, name: str) -> dict:
    return category_config(cfg).get(name) or {}


# ------------------------------------------------------------------ studio
def studio_base(cfg: dict) -> str:
    return (os.environ.get("LGS_BASE") or (cfg.get("studio") or {}).get("base_url")
            or LGS_DEFAULT).rstrip("/")


def studio_token(cfg: dict) -> str:
    """LGS の API トークン。ファイルは再生成され得るので mtime で読み直す。"""
    global _token_cache
    if os.environ.get("LGS_TOKEN"):
        return os.environ["LGS_TOKEN"]
    name = (cfg.get("studio") or {}).get("token_file")
    if not name:   # 未設定の Path("") はカレントフォルダを指してしまう
        return ""
    path = Path(name)
    try:
        mtime = path.stat().st_mtime
        if _token_cache is None or _token_cache[1] != mtime:
            _token_cache = (path.read_text(encoding="utf-8").strip(), mtime)
    except OSError:
        return ""
    return _token_cache[0]


async def _studio(method: str, path: str, *, json_body=None, timeout: float = 30.0):
    cfg = llm.load_config()
    headers = {"Authorization": f"Bearer {studio_token(cfg)}"}
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.request(method, studio_base(cfg) + path,
                                        json=json_body, headers=headers)
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Local Gen Studio に接続できません。"
                                 f"start-studio.bat で起動してください ({exc.__class__.__name__})") from exc
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail")
        except ValueError:
            detail = None
        if resp.status_code == 401:
            detail = ("Local Gen Studio に認証を拒否されました。この番号を別のアプリが使っているか、トークンが一致していません。"
                      "「Local Gen Studio を起動」を押すと、空いている番号で起動し直します")
        if isinstance(detail, list):   # FastAPI の検証エラー
            detail = "; ".join(str(d.get("msg", d)) for d in detail)
        raise HTTPException(resp.status_code, detail or f"Local Gen Studio: HTTP {resp.status_code}")
    return resp.json()


def _gallery_row(r: dict) -> dict:
    meta = r.get("meta") or {}
    gid = r["id"]
    return {"id": gid, "kind": r.get("kind"), "created_at": r.get("created_at"),
            "is_favorite": bool(r.get("is_favorite")),
            "model": meta.get("model"), "seed": meta.get("seed"),
            "width": meta.get("width"), "height": meta.get("height"),
            "prompt_ja": meta.get("prompt_ja", ""), "prompt_en": meta.get("prompt_en", ""),
            "url": f"/studio/files/{gid}",
            "thumb_url": f"/studio/thumbs/{gid}" if r.get("kind") == "image" else None}


@router.get("/studio/status")
async def studio_status(request: Request) -> dict:
    require_local_or_key(request)
    try:
        st = await _studio("GET", "/api/status", timeout=8)
    except HTTPException as exc:
        return {"connected": False, "reason": exc.detail}
    return {"connected": True, "comfy": st.get("comfy"), "ollama": st.get("ollama"),
            "models": [m["id"] for m in st.get("models", [])],
            "video_models": [m["id"] for m in st.get("video_models", [])]}


@router.get("/studio/catalog")
async def studio_catalog(request: Request) -> dict:
    require_local_or_key(request)
    data = await _studio("GET", "/api/models", timeout=8)
    keep = ("id", "steps", "engine", "guidance", "cfg", "fps")
    slim = lambda rows: [{k: m[k] for k in keep if k in m} for m in rows]
    return {"models": slim(data.get("models", [])),
            "video_models": slim(data.get("video_models", [])),
            "use_cases": data.get("use_cases", [])}


@router.get("/studio/gallery")
async def studio_gallery(request: Request, kind: str = "image", limit: int = 60) -> dict:
    require_local_or_key(request)
    rows = await _studio("GET", "/api/gallery", timeout=15)
    items = [_gallery_row(r) for r in rows if r.get("kind") == kind]
    return {"items": items[:max(1, min(limit, 500))], "total": len(items)}


class EnhanceReq(BaseModel):
    text_ja: str = Field(min_length=1, max_length=20000)
    mode: str = "expand"


@router.post("/studio/enhance")
async def studio_enhance(req: EnhanceReq, request: Request) -> dict:
    require_local_or_key(request)
    mode = req.mode if req.mode in ("translate", "expand") else "expand"
    return await _studio("POST", "/api/prompt/enhance",
                         json_body={"text_ja": req.text_ja, "mode": mode}, timeout=240)


@router.post("/studio/generate")
async def studio_generate(request: Request) -> dict:
    """画像生成。本体の検証 (モデル名・サイズ・未成年語の拒否) は LGS 側に任せる。"""
    require_local_or_key(request)
    body = await request.json()
    body.pop("secret", None)   # シークレットは LGS 本体の画面で扱う (中継では保存先が曖昧になる)
    return await _submit_studio("/api/generate", body, 60)


@router.post("/studio/generate-video")
async def studio_generate_video(request: Request) -> dict:
    require_local_or_key(request)
    body = await request.json()
    body.pop("secret", None)
    body.pop("source_secret_file", None)
    return await _submit_studio("/api/generate-video", body, 120)


async def _submit_studio(path: str, body: dict, timeout: float) -> dict:
    """ACE-Step を止めてから投入する。止める〜投入の間に音楽側が ComfyUI を解放しないよう
    同じロックで直列にする (投入後は ComfyUI のキューを見て音楽側が待つ)。"""
    if gpu_switch.music_busy.locked():
        raise HTTPException(409, "音楽か音声を生成中です。終わってから画像・動画を生成してください")
    async with gpu_switch.music_busy:
        try:
            switched = await gpu_switch.for_studio(llm.load_config())
        except gpu_switch.SwitchError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {**await _studio("POST", path, json_body=body, timeout=timeout), "gpu_switch": switched}


@router.get("/studio/jobs/{job_id}")
async def studio_job(job_id: str, request: Request) -> dict:
    require_local_or_key(request)
    job = await _studio("GET", f"/api/jobs/{job_id}", timeout=10)
    keep = ("status", "progress", "progress_text", "generation_id", "error", "kind", "routing_note")
    return {k: job[k] for k in keep if k in job}


@router.post("/studio/jobs/{job_id}/cancel")
async def studio_cancel(job_id: str, request: Request) -> dict:
    require_local_or_key(request)
    return await _studio("POST", f"/api/jobs/{job_id}/cancel", timeout=15)


class FavReq(BaseModel):
    is_favorite: bool


@router.post("/studio/generations/{gid}/favorite")
async def studio_favorite(gid: int, req: FavReq, request: Request) -> dict:
    require_local_or_key(request)
    return await _studio("POST", f"/api/generations/{gid}/favorite",
                         json_body={"is_favorite": req.is_favorite})


@router.delete("/studio/generations/{gid}")
async def studio_delete(gid: int, request: Request) -> dict:
    """LGS 側はゴミ箱へ移すだけ (復元可能)。"""
    require_local_or_key(request)
    return await _studio("DELETE", f"/api/generations/{gid}")


async def _studio_stream(path: str, request: Request) -> Response:
    cfg = llm.load_config()
    headers = {"Authorization": f"Bearer {studio_token(cfg)}"}
    for h in ("range", "if-none-match"):
        if request.headers.get(h):
            headers[h] = request.headers[h]
    client = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=5), trust_env=False)
    try:
        upstream = await client.send(client.build_request("GET", studio_base(cfg) + path,
                                                          headers=headers), stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(502, "Local Gen Studio に接続できません") from exc
    if upstream.status_code >= 400:
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(upstream.status_code, "ファイルを取得できません")
    passthrough = {k: v for k, v in upstream.headers.items() if k.lower() in (
        "content-type", "content-length", "content-range", "accept-ranges", "etag", "cache-control")}

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()
    return StreamingResponse(body(), status_code=upstream.status_code, headers=passthrough)


@router.get("/studio/files/{gid}")
async def studio_file(gid: int, request: Request) -> Response:
    require_local_or_key(request)
    return await _studio_stream(f"/api/files/{gid}", request)


@router.get("/studio/thumbs/{gid}")
async def studio_thumb(gid: int, request: Request) -> Response:
    require_local_or_key(request)
    return await _studio_stream(f"/api/thumbs/{gid}", request)


# ------------------------------------------------------------------ chat
def trim_history(messages: list[dict], budget_chars: int) -> list[dict]:
    """新しい発言から budget_chars に収まる分だけ残す (最新の1件は必ず残す)。"""
    kept, used = [], 0
    for m in reversed(messages):
        size = len(m.get("content") or "")
        if kept and used + size > budget_chars:
            break
        kept.append(m)
        used += size
    return list(reversed(kept))


FILE_NOTE = re.compile(r"^[ \t]*\[作成したファイル: ([^\n]*)\][ \t]*$", re.M)   # 名前に ] があっても行末の ] まで取る


def move_file_notes(messages: list[dict]) -> list[dict]:
    """回答の中の [作成したファイル: ...] の行 (画面が付けたものも、モデルが真似て書いたものも) を外し、
    最新の依頼の前置きにまとめる。回答に残すと、モデルがツールを呼ばずにこの印だけ真似て「作った」と答える
    (2026-11-20 実機)。"""
    files = []
    for m in messages:
        if m["role"] != "assistant" or not FILE_NOTE.search(m.get("content") or ""):
            continue
        for names in FILE_NOTE.findall(m["content"]):
            files += [f.strip() for f in names.split(",") if f.strip()]
        m["content"] = FILE_NOTE.sub("", m["content"]).strip()
    if files:
        last = messages[-1]
        last["content"] = f"(作業フォルダにある、これまでに作ったファイル: {', '.join(dict.fromkeys(files))})\n\n{last['content']}"
    return messages


async def pick_chat_model(cfg: dict, requested: str | None, cat: dict) -> str:
    """明示指定ならそのモデルだけ。auto なら種類の既定 → fallback → default の順で使えるもの。"""
    installed = set(await llm.list_models())
    if requested and requested != "auto":
        ok, status = await llm.model_usable(cfg, requested, installed)
        if ok:
            return requested
        raise HTTPException(400, llm.unusable_reason(llm.resolve(cfg, requested), status))
    order = [cat.get("model")] + list(cat.get("fallback") or []) + [cfg.get("default")]
    for key in dict.fromkeys(k for k in order if k):
        if key in (cfg.get("models") or {}):
            ok, _ = await llm.model_usable(cfg, key, installed)
            if ok:
                return key
    raise HTTPException(503, "チャットに使えるモデルがありません (Ollama の起動とモデル導入を確認してください)")


SECRET_PREFIX = "secret-"   # シークレット会話の ID の頭。作業フォルダを会話の終了時と起動時に消す
_discarded: set[str] = set()   # 破棄済みのシークレット会話 (ID は使い捨てなので増えても小さい)


class ChatMsg(BaseModel):
    role: str
    content: str = Field(max_length=200000)


class ChatReq(BaseModel):
    messages: list[ChatMsg] = Field(min_length=1, max_length=400)
    model: str | None = None
    think: bool | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    system: str | None = Field(default=None, max_length=20000)
    tools: bool | None = None    # ツールを使って作業する (ファイル作成・Web 調査)。None は種類の既定
    commands: bool = False       # run_command を載せる (承認つき)。このPCの画面からだけ受け付ける
    conv: str = Field(default="default", pattern=r"^[A-Za-z0-9-]{1,64}$")   # 作業フォルダ projects/chat_<conv>/
    attach: str | None = Field(default=None, pattern=r"^[a-f0-9]{12}$")   # attach.py の添付。作業フォルダの inputs/ へ写す
    profile: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,32}$")   # 用途 (categories.chat.profiles)。None/auto は依頼文から判定


async def pick_profile_model(cfg: dict, prof: dict) -> str | None:
    """用途の model 並びから、今使える最初のモデル。どれも使えなければ None (種類の既定へ)。"""
    keys = [k for k in profiles.models_of(prof) if k in (cfg.get("models") or {})]
    if not keys:
        return None
    installed = set(await llm.list_models())
    loaded = llama_engine.running()
    if prof.get("prefer_loaded") and loaded in keys and (await llm.model_usable(cfg, loaded, installed))[0]:
        return loaded   # 読み込み済みのモデルで答え、入れ替え待ち (10〜30 秒) を避ける
    for key in keys:
        if (await llm.model_usable(cfg, key, installed))[0]:
            return key
    return None


@router.post("/hub/chat")
async def hub_chat(req: ChatReq, request: Request) -> StreamingResponse:
    require_local_or_key(request)
    if req.commands and not is_pc_local(request):
        raise HTTPException(403, "コマンド実行は、このPCの画面 (127.0.0.1 か localhost) からだけ使えます")
    cfg = llm.load_config()
    cat = _cat(cfg, "chat")
    msgs = [m.model_dump() for m in req.messages if m.role in ("user", "assistant")]
    if not msgs or msgs[-1]["role"] != "user":
        raise HTTPException(400, "最後の発言は user にしてください")
    # 用途 (すばやく / コード / じっくり 等) を依頼文から決め、用途ごとのモデルと設定を使う
    pname, prof = profiles.pick(cat, msgs[-1]["content"], req.profile)
    auto = not req.model or req.model == "auto"
    key = (await pick_profile_model(cfg, prof) if auto and prof else None) \
        or await pick_chat_model(cfg, req.model, cat)
    msgs = move_file_notes(trim_history(msgs, int(cat.get("history_chars", 24000))))
    system = req.system if req.system is not None else cat.get("system")
    if prof.get("system") and req.system is None:
        system = f"{system}\n{prof['system']}" if system else prof["system"]
    if system:
        msgs.insert(0, {"role": "system", "content": system})
    # 画面の「考える」は既定で false を送ってくるので、用途の think は「考える」を切っていても効かせる
    # (オンにした時はオンのまま)。用途を明示しない API 呼び出しも同じ扱い
    think = req.think if req.think else prof.get("think", req.think if req.think is not None else cat.get("think"))
    temperature = req.temperature if req.temperature is not None else prof.get("temperature")
    num_predict = prof.get("num_predict", cat.get("num_predict"))
    info = llm.resolve(cfg, key)
    tool_cfg = cat.get("tools") or {}
    want_tools = req.tools if req.tools is not None else prof.get("tools", tool_cfg.get("enabled", True))
    use_tools = bool(info["tools"] and want_tools)
    commands = use_tools and req.commands
    import attach
    secret = req.conv.startswith(SECRET_PREFIX)
    work = Path(WORKSPACE) / f"chat_{req.conv}"
    # シークレットでは写し終えた元の添付を残さない。再生成で同じ添付がまた届いたら写し済みを使う
    if req.attach and not (secret and (work / "inputs").is_dir() and not (attach.STORE / req.attach).is_dir()):
        await asyncio.to_thread(attach.materialize, req.attach, work)
        if secret:
            await asyncio.to_thread(shutil.rmtree, attach.STORE / req.attach, True)

    async def events():
        started = time.monotonic()
        yield _sse({"model": key, "tag": info["tag"], "for": info.get("for", ""), "tools": use_tools, "commands": commands,
                    "profile": pname, "profile_label": prof.get("label", "")})

        def answer(model, carried):
            agent = use_tools and llm.resolve(cfg, model)["tools"]
            # chat_agent.run は渡した履歴を書き換えるので写しを渡す。答え直しには実行済みのツール結果を
            # 引き継ぎ、同じ操作 (ファイルの書き込み等) を繰り返させない
            ms = [dict(m) for m in msgs] + (carried if agent else [])
            if agent:
                return ms, chat_agent.run(cfg, model, ms, subdir=f"chat_{req.conv}", think=think,
                                          temperature=temperature, opts=tool_cfg, commands=commands)
            return ms, llm.chat_stream(cfg, model, ms, temperature=temperature,
                                       num_ctx=cat.get("num_ctx"), think=think,
                                       num_predict=num_predict)
        try:
            model, carried = key, []
            while True:
                said, meta = "", {}
                ms, stream = answer(model, carried)
                async for ev in stream:
                    if ev.get("done"):
                        meta = ev.get("meta") or {}
                    elif ev.get("keepalive"):
                        yield ": keepalive\n\n"   # SSE のコメント行。中継に切られないための無音対策で、画面は読み飛ばす
                    else:
                        # 拒否かどうかは最終回答 (最後のツール実行より後の発言) で見る
                        said = "" if "tool" in ev else said + (ev.get("content") or "")
                        yield _sse(ev)
                # 回答が拒否だったら無検閲モデル (refusal_fallback) で1回だけ答え直す。画面は retry で書きかけを消す
                retry, usable = await refusal_model(cfg, model, said) if model == key else (None, False)
                if not usable:
                    break
                model = retry
                carried = [m for m in ms if m.get("role") == "tool" or m.get("tool_calls")]
                yield _sse({"retry": True, "model": retry, "tag": llm.resolve(cfg, retry)["tag"]})
            meta["elapsed_sec"] = round(time.monotonic() - started, 2)
            yield _sse({"done": True, "meta": meta})
        except llm.OllamaError as exc:
            yield _sse({"error": str(exc)})
        finally:
            if req.conv in _discarded:   # 生成中に破棄された会話が、後から書いた分を残さない
                shutil.rmtree(work, ignore_errors=True)
    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class ApproveReq(BaseModel):
    approve: bool


@router.post("/hub/chat/approvals/{aid}")
async def hub_chat_approval(aid: str, req: ApproveReq, request: Request) -> dict:
    """チャットの run_command の 実行 / 拒否。このPCの画面からだけ受け付ける。"""
    require_local_or_key(request)
    if not is_pc_local(request):
        raise HTTPException(403, "コマンドの承認は、このPCの画面からだけ行えます")
    if not chat_agent.resolve_approval(aid, req.approve):
        raise HTTPException(409, "その承認要求は存在しないか、既に応答済みです")
    return {"status": "ok"}


@router.delete("/hub/chat/{conv}")
async def hub_chat_discard(conv: str, request: Request, batch: str | None = None) -> dict:
    """シークレット会話の作業フォルダ (添付・作成ファイル) と、未送信の添付 batch を消す。通常の会話は対象外。"""
    require_local_or_key(request)
    if not re.fullmatch(SECRET_PREFIX + r"[A-Za-z0-9-]{1,57}", conv):
        raise HTTPException(400, "シークレット会話の ID ではありません")
    import attach
    _discarded.add(conv)
    dirs = [Path(WORKSPACE) / f"chat_{conv}"]
    if batch:
        dirs.append(attach._batch_dir(batch, create=False)[1])
    for d in dirs:
        await asyncio.to_thread(shutil.rmtree, d, True)
    return {"ok": not any(d.exists() for d in dirs)}


def sweep_secret() -> None:
    """画面を閉じる前にサーバーが落ちた等で残ったシークレット会話の作業フォルダと、シークレットの曲を消す。"""
    for d in Path(WORKSPACE).glob(f"chat_{SECRET_PREFIX}*"):
        shutil.rmtree(d, ignore_errors=True)
    for f in music.MUSIC_OUT.glob(f"{SECRET_PREFIX}*.mp3"):
        f.unlink(missing_ok=True)


class PrewarmReq(BaseModel):
    model: str | None = None


@router.post("/hub/prewarm")
async def hub_prewarm(req: PrewarmReq, request: Request) -> dict:
    """チャット画面を開いた時点でモデルを先読みし、初回応答のロード待ち (実測約25秒) を隠す。
    エージェント実行中は載っているモデルを追い出さないよう何もしない。"""
    require_local_or_key(request)
    from runs import manager
    if manager.running_count():
        return {"model": None, "skipped": "agent_running"}
    if llm.keepwarm_paused:   # 自動読み込みが切なら勝手に載せない (エンジン画面のスイッチ。既定は切)
        return {"model": None, "skipped": "autoload_off"}
    cfg = llm.load_config()
    key = await pick_chat_model(cfg, req.model, _cat(cfg, "chat"))
    task = asyncio.create_task(llm.prewarm(cfg, key))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return {"model": key}


def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


# ------------------------------------------------------------------ music
LYRICS_SCHEMA = {"type": "object", "required": ["style", "lyrics"], "properties": {
    "style": {"type": "string"}, "lyrics": {"type": "string"}}}


class LyricsReq(BaseModel):
    theme: str = Field(min_length=1, max_length=4000)
    language: str = "ja"
    duration: float | None = None


@router.post("/hub/lyrics")
async def hub_lyrics(req: LyricsReq, request: Request) -> dict:
    """テーマから ACE-Step 向けの曲調タグ (英語) と構成タグ付き歌詞を下書きする。"""
    require_local_or_key(request)
    cfg = llm.load_config()
    cat = _cat(cfg, "music")
    key = await pick_chat_model(cfg, cat.get("lyrics_model"), _cat(cfg, "chat"))
    lines = "短め (8〜12行)" if (req.duration or 30) <= 45 else "標準 (16〜24行)"
    system = ("あなたは作詞家です。JSON だけを返します。style は ACE-Step に渡す英語の曲調タグを"
              "カンマ区切りで (例: j-pop, upbeat, female vocal, piano, 120 bpm)。lyrics は "
              "[verse] [chorus] [bridge] などの構成タグを行頭に置いた歌詞。"
              f"歌詞の言語は {req.language}、長さは{lines}。")
    try:
        msg = await llm.chat(cfg, key, [{"role": "system", "content": system},
                                        {"role": "user", "content": req.theme}],
                             json_schema=LYRICS_SCHEMA, think=False, num_predict=1500,
                             timeout=180, retries=1)
        data = json.loads(msg.get("content") or "{}")
    except (llm.OllamaError, json.JSONDecodeError) as exc:
        raise HTTPException(502, f"歌詞の下書きに失敗しました: {exc}") from exc
    return {"style": str(data.get("style", "")).strip(),
            "lyrics": str(data.get("lyrics", "")).strip(), "model": key}


async def free_vram_for_generation(cfg: dict, cat: dict, running_runs: int) -> list[str]:
    """生成前に Ollama のモデルを降ろす。エージェント実行中は奪わない (再ロードの往復になる)。"""
    if not cat.get("unload_llm") or running_runs:
        return []
    stopped = await llama_engine.stop()   # llama-server のモデルも降ろす
    tags = await llm.loaded_model_tags()
    if not tags:
        return [stopped] if stopped else []
    async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
        for tag in tags:
            try:
                await client.post(f"{llm.OLLAMA_BASE}/api/generate",
                                  json={"model": tag, "keep_alive": 0})
            except httpx.HTTPError:
                pass
    return ([stopped] if stopped else []) + tags


class MusicReq(BaseModel):
    model: str | None = None
    prompt: str = Field(min_length=1, max_length=4000)
    lyrics: str | None = Field(default=None, max_length=20000)
    duration: float | None = None
    seed: int | None = None
    instrumental: bool = False
    vocal_language: str | None = None
    title: str | None = Field(default=None, max_length=200)
    secret: bool = False   # 一覧に出さずメタ情報も書かない。画面が終了時に消す


def _music_running() -> int:
    from runs import manager
    return manager.running_count()


@router.get("/music/models")
async def music_models(request: Request) -> dict:
    require_local_or_key(request)
    return await music.music_catalog(llm.load_config())


@router.post("/music/generate")
async def music_generate(req: MusicReq, request: Request) -> dict:
    require_local_or_key(request)
    cfg = llm.load_config()
    cat = _cat(cfg, "music")
    key = req.model or cat.get("model") or "music"
    duration = req.duration if req.duration is not None else cat.get("duration")
    if (cfg.get("models") or {}).get(key, {}).get("kind") != "music":
        raise HTTPException(400, f"音楽生成モデルが見つかりません: {key}")
    async with gpu_switch.music_busy:   # 生成中に画像側が ACE-Step を止めないように
        unloaded = await free_vram_for_generation(cfg, cat, _music_running())
        try:
            switched = await gpu_switch.for_music(cfg)
            result = await music.generate_music(
                cfg, key, req.prompt, lyrics=req.lyrics, duration=duration, seed=req.seed,
                instrumental=req.instrumental, vocal_language=req.vocal_language)
        except music.MusicInputError as exc:
            raise HTTPException(400, str(exc)) from exc
        except gpu_switch.SwitchError as exc:
            raise HTTPException(409, str(exc)) from exc
        except music.MusicError as exc:
            raise HTTPException(502, str(exc)) from exc
    meta = {"title": (req.title or "").strip() or req.prompt[:40], "prompt": req.prompt,
            "lyrics": "" if req.instrumental else (req.lyrics or ""),
            "instrumental": req.instrumental, "created_at": time.time(),
            **{k: result.get(k) for k in ("duration", "elapsed_sec", "model", "seed")}}
    path = Path(result["path"])
    if req.secret:
        result["file"] = SECRET_PREFIX + path.name
        path = path.replace(path.with_name(result["file"]))
        if await request.is_disconnected():   # 生成中に画面を閉じていたら、消す人がいないので残さない
            path.unlink(missing_ok=True)
    else:
        try:
            path.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass   # メタ情報は一覧表示用。保存に失敗しても音声は返す
    return {**meta, "file": result["file"], "url": "/music/file/" + result["file"],
            "unloaded": unloaded, "gpu_switch": switched}


def list_music(root: Path, limit: int = 100) -> list[dict]:
    if not root.is_dir():
        return []
    files = sorted((p for p in root.glob("*.mp3") if not p.name.startswith(SECRET_PREFIX)),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    items = []
    for p in files[:limit]:
        meta = {}
        side = p.with_suffix(".json")
        if side.is_file():
            try:
                meta = json.loads(side.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
        items.append({"title": meta.get("title") or p.stem[:8], **meta, "file": p.name,
                      "url": "/music/file/" + p.name,
                      "created_at": meta.get("created_at") or p.stat().st_mtime})
    return items


def _music_path(name: str) -> Path:
    root = music.MUSIC_OUT.resolve()
    path = (root / name).resolve()
    if not name or "/" in name or "\\" in name or path.parent != root or path.suffix != ".mp3":
        raise HTTPException(400, "音声ファイル名が不正です")
    if not path.is_file():
        raise HTTPException(404, "音声ファイルが見つかりません")
    return path


@router.get("/music/list")
async def music_list(request: Request) -> dict:
    require_local_or_key(request)
    return {"items": list_music(music.MUSIC_OUT)}


@router.get("/music/file/{name}")
async def music_file(name: str, request: Request):
    require_local_or_key(request)
    return FileResponse(_music_path(name), media_type="audio/mpeg", filename=name)


@router.delete("/music/file/{name}")
async def music_delete(name: str, request: Request) -> dict:
    require_local_or_key(request)
    path = _music_path(name)
    path.unlink()
    path.with_suffix(".json").unlink(missing_ok=True)
    return {"deleted": name}


# ------------------------------------------------------------------ speech
class SpeechReq(BaseModel):
    engine: str
    text: str = Field(min_length=1, max_length=speech.MAX_TEXT)
    language: str | None = Field(default=None, max_length=20)
    voice: str | None = Field(default=None, max_length=100)   # 保存した声の名前
    voice_text: str | None = Field(default=None, max_length=2000)
    style: str | None = Field(default=None, max_length=1000)
    speaker: str | None = Field(default=None, max_length=50)
    seed: int | None = None
    title: str | None = Field(default=None, max_length=200)


class VoiceFromReq(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    text: str | None = Field(default=None, max_length=2000)


VOICE_NAME_RE = re.compile(r"^[\w\-]{1,60}$")


def _speech_dir_file(root: Path, name: str, what: str) -> Path:
    root = root.resolve()
    path = (root / name).resolve()
    if not name or "/" in name or "\\" in name or path.parent != root or path.suffix != ".wav":
        raise HTTPException(400, f"{what}の名前が不正です")
    if not path.is_file():
        raise HTTPException(404, f"{what}が見つかりません")
    return path


def _speech_path(name: str) -> Path:
    return _speech_dir_file(speech.SPEECH_OUT, name, "音声ファイル")


def _voice_path(name: str) -> Path:
    if not VOICE_NAME_RE.match(name or ""):
        raise HTTPException(400, "声の名前が不正です")
    return _speech_dir_file(speech.VOICES_DIR, name + ".wav", "声の見本")


def _read_meta(path: Path) -> dict:
    try:
        return json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


@router.get("/speech/engines")
async def speech_engines(request: Request) -> dict:
    """エンジンの固定情報。サーバーは起動しない。"""
    require_local_or_key(request)
    cfg = llm.load_config()
    return {"engines": [{"key": k, **v} for k, v in speech.ENGINES.items()], "languages": speech.LANGS,
            "default": speech.category(cfg).get("engine") or next(iter(speech.ENGINES)),
            "idle_unload_sec": speech.idle_unload_sec(cfg), "ffmpeg": bool(shutil.which("ffmpeg"))}


@router.post("/speech/generate")
async def speech_generate(req: SpeechReq, request: Request) -> dict:
    require_local_or_key(request)
    cfg = llm.load_config()
    ref = str(_voice_path(req.voice)) if req.voice else None
    try:
        result = await speech.synthesize(
            cfg, req.engine, req.text, language=req.language, ref_audio=ref, ref_text=req.voice_text,
            style=req.style, speaker=req.speaker, seed=req.seed,
            keep_loaded=speech.idle_unload_sec(cfg) > 0)   # 続けて作れるよう、しばらく経ってから降ろす
    except speech.SpeechInputError as exc:
        raise HTTPException(400, str(exc)) from exc
    except gpu_switch.SwitchError as exc:
        raise HTTPException(409, str(exc)) from exc
    except speech.SpeechError as exc:
        raise HTTPException(502, str(exc)) from exc
    speech.SPEECH_OUT.mkdir(parents=True, exist_ok=True)
    path = speech.SPEECH_OUT / (uuid.uuid4().hex[:12] + ".wav")
    path.write_bytes(result["wav"])
    meta = {"title": (req.title or "").strip() or req.text[:40], "text": req.text, "engine": req.engine,
            "language": req.language, "style": req.style or "", "speaker": req.speaker or "",
            "voice": req.voice or "", "seed": req.seed, "elapsed": result["elapsed"],
            "duration": speech.wav_seconds(path), "created_at": time.time()}
    try:
        path.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass   # メタ情報は一覧表示用。保存に失敗しても音声は返す
    return {**meta, "file": path.name, "url": "/speech/file/" + path.name}


@router.get("/speech/list")
async def speech_list(request: Request) -> dict:
    require_local_or_key(request)
    root = speech.SPEECH_OUT
    files = sorted(root.glob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)[:100] if root.is_dir() else []
    items = []
    for p in files:
        meta = _read_meta(p)
        items.append({"title": meta.get("title") or p.stem, **meta, "file": p.name, "url": "/speech/file/" + p.name,
                      "created_at": meta.get("created_at") or p.stat().st_mtime})
    return {"items": items}


@router.get("/speech/file/{name}")
async def speech_file(name: str, request: Request):
    require_local_or_key(request)
    return FileResponse(_speech_path(name), media_type="audio/wav", filename=name)


@router.delete("/speech/file/{name}")
async def speech_delete(name: str, request: Request) -> dict:
    require_local_or_key(request)
    path = _speech_path(name)
    path.unlink()
    path.with_suffix(".json").unlink(missing_ok=True)
    return {"deleted": name}


def _voice_item(p: Path) -> dict:
    meta = _read_meta(p)
    return {"name": p.stem, "text": meta.get("text", ""), "duration": speech.wav_seconds(p),
            "url": f"/speech/voices/{p.stem}/file", "created_at": p.stat().st_mtime}


def _new_voice_name(want: str) -> str:
    base = re.sub(r"[^\w\-]+", "_", want or "").strip("_")[:50] or "voice"
    name = base
    while (speech.VOICES_DIR / (name + ".wav")).exists():
        name = f"{base}-{uuid.uuid4().hex[:4]}"
    return name


async def _store_voice(data: bytes, want: str, text: str, start: float = 0) -> dict:
    name = _new_voice_name(want)
    path = speech.VOICES_DIR / (name + ".wav")
    try:
        await speech.save_voice(data, path, start)
    except speech.SpeechInputError as exc:
        raise HTTPException(400, str(exc)) from exc
    except speech.SpeechError as exc:
        raise HTTPException(502, str(exc)) from exc
    if text.strip():
        path.with_suffix(".json").write_text(json.dumps({"text": text.strip()}, ensure_ascii=False), encoding="utf-8")
    return _voice_item(path)


@router.get("/speech/voices")
async def speech_voices(request: Request) -> dict:
    require_local_or_key(request)
    root = speech.VOICES_DIR
    files = sorted(root.glob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True) if root.is_dir() else []
    return {"items": [_voice_item(p) for p in files]}


@router.post("/speech/voices")
async def speech_voice_upload(request: Request, file: UploadFile = File(...), name: str = Form(""),
                              text: str = Form(""), start: float = Form(0, ge=0, le=86400)) -> dict:
    """声の見本を登録する。マイク録音 (webm/ogg/m4a) や動画の音声も、ffmpeg で start 秒から mono wav (30秒) にする。"""
    require_local_or_key(request)
    data = await file.read(speech.MEDIA_MAX_BYTES + 1)
    return await _store_voice(data, name or Path(file.filename or "").stem, text, start)


@router.post("/speech/describe")
async def speech_describe(request: Request, file: UploadFile = File(...), hint: str = Form("", max_length=500)) -> dict:
    """画像・動画の見た目から、似合う声の説明文を書く (説明は /speech/generate の style へ渡して声を作る)。"""
    require_local_or_key(request)
    data = await file.read(speech.MEDIA_MAX_BYTES + 1)
    try:
        return await speech.describe_voice(llm.load_config(), data, hint)
    except speech.SpeechInputError as exc:
        raise HTTPException(400, str(exc)) from exc
    except gpu_switch.SwitchError as exc:
        raise HTTPException(409, str(exc)) from exc
    except speech.SpeechError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.post("/speech/voices/from/{file}")
async def speech_voice_from(file: str, req: VoiceFromReq, request: Request) -> dict:
    """生成した音声を声の見本として保存する (文字起こしは生成時の文章)。"""
    require_local_or_key(request)
    src = _speech_path(file)
    meta = _read_meta(src)
    text = req.text if req.text is not None else meta.get("text", "")
    return await _store_voice(src.read_bytes(), req.name or meta.get("title", ""), text)


@router.get("/speech/voices/{name}/file")
async def speech_voice_file(name: str, request: Request):
    require_local_or_key(request)
    return FileResponse(_voice_path(name), media_type="audio/wav", filename=name + ".wav")


@router.delete("/speech/voices/{name}")
async def speech_voice_delete(name: str, request: Request) -> dict:
    require_local_or_key(request)
    path = _voice_path(name)
    path.unlink()
    path.with_suffix(".json").unlink(missing_ok=True)
    return {"deleted": name}


class BatchReq(BaseModel):
    engine: str
    csv: str = Field(min_length=1, max_length=600_000)
    voice: str | None = Field(default=None, max_length=100)
    voice_text: str | None = Field(default=None, max_length=2000)
    language: str | None = Field(default=None, max_length=20)
    style: str | None = Field(default=None, max_length=1000)
    speaker: str | None = Field(default=None, max_length=50)
    seed: int | None = None
    format: str = "wav"
    normalize: bool = True
    name: str | None = Field(default=None, max_length=100)


def _batch_or_404(job: str) -> dict:
    try:
        found = speech_batch.get(job)
    except speech.SpeechInputError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not found:
        raise HTTPException(404, "書き出しが見つかりません")
    return found


@router.post("/speech/batch")
async def speech_batch_start(req: BatchReq, request: Request) -> dict:
    """セリフ一覧 (CSV) をまとめて音声にし、id 名のファイルと ZIP に書き出す。進み具合は GET /speech/batch/{job}。"""
    require_local_or_key(request)
    names = {req.voice} if req.voice else set()
    try:
        lines = speech_batch.parse_lines(req.csv)
    except speech.SpeechInputError as exc:
        raise HTTPException(400, str(exc)) from exc
    names |= {ln["voice"] for ln in lines if ln["voice"]}
    voices = {}
    for n in names:   # 見つからない声は start が名前を挙げて断る
        try:
            p = _voice_path(n)
        except HTTPException:
            continue
        text = req.voice_text if n == req.voice and req.voice_text is not None else _read_meta(p).get("text", "")
        voices[n] = (str(p), text or None)
    try:
        return speech_batch.start(llm.load_config(), engine=req.engine, csv_text=req.csv, voices=voices,
                                  voice=req.voice, language=req.language, style=req.style, speaker=req.speaker,
                                  seed=req.seed, fmt=req.format, normalize=req.normalize, name=req.name or "")
    except speech.SpeechInputError as exc:
        raise HTTPException(400, str(exc)) from exc
    except gpu_switch.SwitchError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/speech/batch")
async def speech_batch_list(request: Request) -> dict:
    require_local_or_key(request)
    return {"items": speech_batch.list_jobs()}


@router.get("/speech/batch/{job}")
async def speech_batch_get(job: str, request: Request) -> dict:
    require_local_or_key(request)
    return _batch_or_404(job)


@router.post("/speech/batch/{job}/cancel")
async def speech_batch_cancel(job: str, request: Request) -> dict:
    require_local_or_key(request)
    _batch_or_404(job)
    return speech_batch.cancel(job)


@router.get("/speech/batch/{job}/zip")
async def speech_batch_zip(job: str, request: Request):
    require_local_or_key(request)
    found = _batch_or_404(job)
    path = speech_batch.zip_path(job)
    if not path:
        raise HTTPException(404, "ZIP はまだできていません")
    safe = re.sub(r"[^\w\-]+", "_", found["name"]).strip("_") or job
    return FileResponse(path, media_type="application/zip", filename=f"{safe}.zip")


@router.delete("/speech/batch/{job}")
async def speech_batch_delete(job: str, request: Request) -> dict:
    require_local_or_key(request)
    _batch_or_404(job)
    try:
        await asyncio.to_thread(speech_batch.delete, job)
    except gpu_switch.SwitchError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"deleted": job}


# ------------------------------------------------------------------ categories
@router.get("/hub/categories")
async def hub_categories(request: Request) -> dict:
    """UI の種類切替に使う定義と、チャットで選べるモデル一覧。"""
    require_local_or_key(request)
    cfg = llm.load_config()
    cats = category_config(cfg)
    want = set((cats.get("chat") or {}).get("candidates") or [])
    chat_models = []
    for key, m in (cfg.get("models") or {}).items():
        if m.get("kind") == "music" or m.get("tier") == "archive" or m.get("hidden"):
            continue
        if want and not want & set(m.get("strengths") or []):
            continue
        chat_models.append({"key": key, "tag": m.get("tag"), "label": m.get("label", ""),
                            "for": m.get("for", ""), "backend": m.get("backend", "ollama")})
    public = {name: {k: v for k, v in c.items() if k != "system"} for name, c in cats.items()}
    return {"categories": public, "chat_models": chat_models, "can_commands": is_pc_local(request)}


def register(app) -> None:
    app.include_router(router)
    sweep_secret()

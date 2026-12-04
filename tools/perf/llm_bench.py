"""OpenAI互換 /v1/chat/completions をストリームで叩き、TTFT と生成 tok/s を測る。

使い方: python tools/perf/llm_bench.py --base http://127.0.0.1:11434/v1 --model qwen3.6:35b [--runs 3]
出力は1行JSON(中央値)。生成速度は「最初のトークン以降の文字片数/秒」ではなく
サーバーが返す usage.completion_tokens を経過時間で割る(無ければ片数で近似)。
"""
from __future__ import annotations

import argparse
import json
import statistics
import time

import httpx

PROMPTS = {
    "short": "日本語で、TCPとUDPの違いを3行で説明して。",
    "long": ("次の要件のPython関数を書いて説明して: CSVを読み、列ごとの平均・中央値・欠損数を辞書で返す。"
             "型ヒント付き、標準ライブラリのみ。" + "背景: " + "データ品質チェックの自動化を進めている。" * 60),
}


def once_native(base: str, model: str, prompt: str, max_tokens: int, extra: dict) -> dict:
    """Ollama ネイティブ /api/chat (アプリと同じ経路。num_ctx 等は extra["options"])。"""
    opts = {"num_predict": max_tokens, "temperature": 0.2, **extra.get("options", {})}
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": True,
            "options": opts, **{k: v for k, v in extra.items() if k != "options"}}
    t0 = time.perf_counter(); ttft = None; last = {}
    with httpx.Client(trust_env=False) as c, c.stream("POST", base.rstrip("/") + "/api/chat", json=body, timeout=900) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if not line:
                continue
            j = json.loads(line)
            m = j.get("message", {})
            if ttft is None and (m.get("content") or m.get("thinking")):
                ttft = time.perf_counter() - t0
            if j.get("done"):
                last = j
    total = time.perf_counter() - t0
    n = last.get("eval_count", 0); ed = last.get("eval_duration", 0) / 1e9
    return {"ttft": ttft, "total": total, "tokens": n, "tps": n / ed if ed else 0,
            "prompt_tokens": last.get("prompt_eval_count")}


def once(base: str, model: str, prompt: str, max_tokens: int, extra: dict, native: bool = False) -> dict:
    if native:
        return once_native(base, model, prompt, max_tokens, extra)
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": True,
            "max_tokens": max_tokens, "temperature": 0.2, **extra}
    # stream_options.include_usage は llama-server で初回チャンクを遅らせるため付けない。
    # トークン数は llama-server の timings、無ければ usage、どちらも無ければ片数で近似する。
    t0 = time.perf_counter(); ttft = None; pieces = 0; usage = None; timings = None
    with httpx.Client(trust_env=False) as c, c.stream("POST", base.rstrip("/") + "/chat/completions", json=body, timeout=900) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            j = json.loads(data)
            if j.get("usage"):
                usage = j["usage"]
            if j.get("timings"):
                timings = j["timings"]
            for ch in j.get("choices", []):
                d = ch.get("delta", {})
                if d.get("content") or d.get("reasoning_content") or d.get("reasoning"):
                    if ttft is None:
                        ttft = time.perf_counter() - t0
                    pieces += 1
    total = time.perf_counter() - t0
    if timings:
        return {"ttft": ttft, "total": total, "tokens": timings.get("predicted_n", 0),
                "tps": timings.get("predicted_per_second", 0), "prompt_tokens": timings.get("prompt_n")}
    ntok = (usage or {}).get("completion_tokens") or pieces
    gen = max(total - (ttft or 0), 1e-6)
    return {"ttft": ttft, "total": total, "tokens": ntok, "tps": (ntok - 1) / gen if ntok > 1 else 0,
            "prompt_tokens": (usage or {}).get("prompt_tokens")}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--prompt", default="short", choices=list(PROMPTS))
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--max-tokens", type=int, default=256)
    ap.add_argument("--extra", default="{}", help="追加のリクエストJSON")
    ap.add_argument("--label", default="")
    ap.add_argument("--native", action="store_true", help="Ollama /api/chat を使う(base はポートまで)")
    a = ap.parse_args()
    extra = json.loads(a.extra)
    cold = once(a.base, a.model, PROMPTS[a.prompt], a.max_tokens, extra, a.native)
    warm = [once(a.base, a.model, PROMPTS[a.prompt], a.max_tokens, extra, a.native) for _ in range(a.runs)]
    med = lambda k: round(statistics.median(w[k] for w in warm), 3)
    print(json.dumps({"label": a.label or a.model, "prompt": a.prompt, "cold_ttft": round(cold["ttft"] or -1, 2),
                      "ttft": med("ttft"), "tps": round(med("tps"), 1), "tokens": med("tokens"),
                      "prompt_tokens": warm[0]["prompt_tokens"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()

# 大型モデルの高速化と用途別の特化 (2026-12-05)

設計: Antigravity (Gemini) / 実装・実測: Claude / レビュー: Codex。
環境: RX 9070 XT 16GB (Vulkan) / RAM 64GB / Ryzen 7 9700X / Ollama 0.40.21 / llama.cpp b12986。

## 結論

- Ollama の代わりに llama.cpp (llama-server, Vulkan 版) で動かすと、同じ重みのままで生成が 1.5〜2.5 倍速くなる。
- アプリには `llama_engine.py` を足し、models.yaml の `serve:` を持つモデルが呼ばれた時に llama-server を自動で起動・入れ替え・停止する。
- チャットは依頼文から用途 (コード / じっくり / 文章 / 調べもの / すばやく) を判定し、用途ごとのモデルと設定を使う。エージェントも用途ごとの専用モデルを選ぶ。

## 実測 (生成 tok/s、プロンプト約550トークン、思考なし、中央値)

| モデル | Ollama | llama.cpp | 倍率 | 設定 |
|---|---|---|---|---|
| gemma4:26b-a4b (MoE) | 60.4 | 106.2 | 1.76 | `-ngl 99` |
| qwen3.8:27b (dense) | 12.4 | 31.3 | 2.52 | `-ngl 99 --spec-type draft-mtp --spec-draft-n-max 5` |
| qwen3.6:35b (MoE, 現行最大) | 28.2 | 43〜44 | 約1.55 | `-ngl 99 --n-cpu-moe 4〜6` (Ollama の blob を変換) |
| gpt-oss:20b | 104 | (Ollama 版 GGUF は読めない) | - | |
| qwen3.8-distill:9b | 92.0 | 95.6 | 1.04 | VRAM に全部載る小型は差が小さい |

アプリ経由 (/hub/chat、思考なし):

| | 初回 (読み込み込み) TTFT | 2回目以降 TTFT | 生成 (字/秒) |
|---|---|---|---|
| gemma (Ollama) | 29.3 s | 0.16〜0.22 s | 106〜119 |
| gemma_fast (llama.cpp) | 20.1 s | 0.15 s | 183 |
| smart_fast (llama.cpp, コード用途) | 29.0 s | 0.19 s | 123 |

llm.chat_stream 直 (同じ短い依頼): gemma 初回 21.9 s → gemma_fast 14.7 s、2回目 0.09 s → 0.04 s。

## 分かったこと

- **127.0.0.1:11434 は別の Ollama (CPU 専用)**。`localhost` (::1) 側が GPU 版。127.0.0.1 で測ると gpt-oss:20b が 12.9 tok/s (GPU 版は 115)。
  CPU 版は vault-search の frontier-precompute が使っていて、qwen4:35b-a3b などを RAM に載せる。MoE の CPU 退避と RAM・メモリ帯域を取り合うので、測定値のばらつきの原因になる。
- **ROCm 版の llama.cpp 配布物は GPU を認識しない** (`Available devices: (none)`)。Vulkan 版を使う。
- **Ollama の GGUF は llama.cpp で読めないものがある**。gemma4 / qwen3.8 (dense) / deepseek-r1 / granite / distill は読めた。
  qwen35moe (qwen3.6:35b) はメタデータとテンソル名の違いで読めないので `tools/perf/ollama_qwen35moe_to_llamacpp.py` で変換する (1.5分・ディスク 23GB)。
  変換版の MTP 層は受理率 0% (並びの規約が違う) なので投機デコードには使えない。本体は正常に動く。
- **MTP 投機デコードはドラフト長で大きく変わる**。qwen3.8:27b で n=2: 19.1 / 3: 22.0 / 5: 31.3 / 8: 22.0 tok/s。
- `--fit` (自動配置) に任せると層を CPU へ逃がして遅くなる (qwen3.8:27b で 11.8 tok/s)。`-ngl 99` を明示する。
- ベンチの落とし穴: httpx の `trust_env` と `stream_options.include_usage` で TTFT が 0.5 秒ほど水増しされる。`tools/perf/llm_bench.py` は両方を避けている。

## 仕組み

- `llama_engine.py`: llama-server を1つだけ動かす。別の設定のモデルが呼ばれたら、使用中の要求が終わるのを待って入れ替える。
  起動前に Ollama のモデルを降ろし、Ollama のモデルが呼ばれたら llama-server を止める。15分使われなければ止める。
  画像・動画・音楽の生成前と「VRAM を空ける」でも止める。
- `profiles.py`: 用途の判定 (正規表現のみ。LLM に聞かないので初回応答が遅れない)。
- models.yaml: `gemma_fast` / `smart_fast` / `pro_fast`、`llama_engine` 節、`categories.chat.profiles`、`categories.agent.profiles`。

## 再現

```
python tools/perf/llm_bench.py --base http://127.0.0.1:8090/v1 --model x --prompt long --runs 2 --extra '{"chat_template_kwargs":{"enable_thinking":false}}'
python tools/perf/llm_bench.py --native --base http://localhost:11434 --model gemma4:26b-a4b-it-qat --prompt long --extra '{"think":false,"options":{"num_ctx":8192}}'
```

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
| qwen3.6:35b (MoE) | 28.2 | **62.7** | **2.22** | `--n-cpu-moe 4 --spec-type draft-mtp --spec-draft-n-max 3` (Ollama 版本体 + unsloth 版 MTP 層) |
| qwen4:35b-a3b (実効56B, 現行最大) | 15.4 | **34.0** | **2.21** | `--n-cpu-moe 20` (Ollama の blob をそのまま) |
| gpt-oss:20b | 104 | (Ollama 版 GGUF は読めない) | - | |
| qwen3.8-distill:9b | 92.0 | 95.6 | 1.04 | VRAM に全部載る小型は差が小さい |

アプリ経由 (/hub/chat、思考なし):

| | 初回 (読み込み込み) TTFT | 2回目以降 TTFT | 生成 (字/秒) |
|---|---|---|---|
| gemma (Ollama) | 29.3 s | 0.16〜0.22 s | 106〜119 |
| gemma_fast (llama.cpp) | 20.1 s | 0.15 s | 183 |
| smart_fast (llama.cpp, コード用途) | 29.0 s | 0.19 s | 123 |

llm.chat_stream 直 (同じ短い依頼): gemma 初回 21.9 s → gemma_fast 14.7 s、2回目 0.09 s → 0.04 s。

## 第2ループ (Antigravity の設計: 常駐・読み込み方式・入れ替え削減)

| 項目 | 前 | 後 | 倍率 |
|---|---|---|---|
| **より大きいモデル**: qwen4:35b-a3b (実効56B) 生成 | Ollama 15.4 tok/s | llama.cpp 34.0 tok/s | **2.2倍** |
| qwen4:35b-a3b 冷起動 TTFT | Ollama 63.7 s | 準備完了 約15 s | **約1/4** |
| アプリ経由のチャット冷起動 TTFT (gemma) | Ollama 29.3 s | gemma_fast 12.4 s (`-lm none`) | **0.42倍** |
| エージェント同一課題 (wc.py 作成と動作確認) | smart (Ollama) 303.8 s・10反復 | smart_fast 58.8〜65.3 s・3〜6反復 | **約5倍** |
| アプリ経由の生成 (gemma, 字/秒) | 106〜119 | 240〜262 | 約2.2倍 |

- `--load-mode none` は VRAM に全部載るモデルだけ速い (gemma: 準備 15〜19 s → 約8 s、生成 108.5 tok/s で変わらず)。
  VRAM からはみ出すモデルでは生成が落ちる (qwen3.8:27b 37→16、qwen3.6:35b 43→34) ので使わない。
- qwen4 の MTP は受理率 64% でも 13 tok/s に落ちる (専門家の CPU 計算が増える)。`--n-cpu-moe` は 14〜20 で同速、10 は 11.5。
- 用途の割り当て: チャットの「コード」「じっくり」は smart_fast を共有し `prefer_loaded` で読み込み済みを優先、
  エージェントは smart_fast にそろえた (deep だけ qwen4_fast)。80B (Qwen3-Coder-Next 38GB) は、別サービスの CPU 版 Ollama と
  RAM を取り合う (合計 64GB を超える) ので見送った。

## 第3ループ (MTP 版 35B)

- unsloth/Qwen3.6-35B-A3B-MTP-GGUF (UD-Q4_K_XL) 単体は MTP で 61.8 tok/s 出たが、思考なし・温度0.2 の回答の質が Ollama 版より低かった
  (素数判定で誤ったコード、四季の紹介で同じ文の繰り返し)。
- そこで Ollama 版本体に unsloth 版の MTP 層 (blk.40, 20 テンソル) だけを移植した (`tools/perf/graft_mtp.py`)。
  下書きの採否は本体が決めるので回答は本体と同じ質のまま、62.7 tok/s (受理率65%)。
- アプリ経由 (コード用途): 冷起動 TTFT smart (Ollama) 28.6 s → smart_fast 15.0 s、生成 117 → 186 字/秒。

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

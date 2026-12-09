import bench


def test_fmt_timing_tolerates_none_values_from_openai_backend():
    # llama-server (backend: openai) は load_ms / tok_per_s を None で返す
    x = {"ttft_ms": 891.0, "wall_ms": 6969.0, "load_ms": None, "prompt_eval_ms": None,
         "eval_ms": None, "total_ms": None, "tok_per_s": None, "prompt_tokens": 38, "eval_tokens": 235}
    s = bench._fmt_timing(x)
    assert "ロード 0.0s" in s and "235 tokens" in s and "所要 7.0s" in s

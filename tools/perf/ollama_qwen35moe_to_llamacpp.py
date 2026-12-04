"""Ollama 版 qwen35moe (qwen3.6:35b 等) の GGUF を llama.cpp で読める形に書き換える。

Ollama の GGUF は llama.cpp (b12986) と次の点が違い、そのままでは読めない
(error: qwen35moe.rope.dimension_sections has wrong array length; expected 4, got 3)。
  - rope.dimension_sections が3要素 (llama.cpp は4要素。末尾に 0 を足す)
  - MTP 層が mtp.* という独自名 (llama.cpp は blk.<n>.* と blk.<n>.nextn.*)。block_count も +1
  - ssm_dt → ssm_dt.bias、ffn_gate_inp_shexp の形が (n,1) → (n,)
  - vision (v.*) が同じファイルに入っている (llama.cpp は mmproj として別ファイル)
重みの値はそのまま写す (名前・形・メタデータだけを直す)。

使い方: python tools/perf/ollama_qwen35moe_to_llamacpp.py <Ollama blob> <出力.gguf>
"""
from __future__ import annotations

import re
import sys

import numpy as np
from gguf import GGUFReader, GGUFValueType, GGUFWriter

ARCH = "qwen35moe"


def rename(name: str, n_layer: int) -> str | None:
    if name.startswith("v.") or name.startswith("mm."):
        return None
    fixed = {"mtp.fc.weight": "nextn.eh_proj.weight",
             "mtp.pre_fc_norm_embedding.weight": "nextn.enorm.weight",
             "mtp.pre_fc_norm_hidden.weight": "nextn.hnorm.weight",
             "mtp.norm.weight": "nextn.shared_head_norm.weight"}
    if name in fixed:
        return f"blk.{n_layer}.{fixed[name]}"
    name = re.sub(r"^mtp\.layers\.0\.", f"blk.{n_layer}.", name)
    if re.fullmatch(r"blk\.\d+\.ssm_dt", name):
        name += ".bias"
    return name


def field_value(f):
    t = f.types[0]
    if t == GGUFValueType.ARRAY:
        sub = f.types[1]
        if sub == GGUFValueType.STRING:
            return [bytes(f.parts[i]).decode("utf-8") for i in f.data], t, sub
        return [f.parts[i].tolist()[0] for i in f.data], t, sub
    if t == GGUFValueType.STRING:
        return bytes(f.parts[f.data[0]]).decode("utf-8"), t, None
    return f.parts[f.data[0]].tolist()[0], t, None


def main(src: str, dst: str) -> None:
    r = GGUFReader(src)
    n_layer = int(r.fields[f"{ARCH}.block_count"].parts[-1][0])
    w = GGUFWriter(dst, ARCH)
    for key, f in r.fields.items():
        if key.startswith("GGUF.") or key == "general.architecture" or f"{ARCH}.vision" in key:
            continue
        val, t, sub = field_value(f)
        if key == f"{ARCH}.block_count":
            val = n_layer + 1
        if key == f"{ARCH}.rope.dimension_sections" and len(val) == 3:
            val = val + [0]
        if key == f"{ARCH}.attention.head_count_kv" and isinstance(val, list):
            # 層ごとの配列 (線形注意層は 0) は MTP 層の分だけ長さが合わなくなる。全注意層の値を1つ書く
            val, t, sub = max(val), GGUFValueType.UINT32, None
        if t == GGUFValueType.ARRAY:
            w.add_key_value(key, val, t, sub_type=sub)
        else:
            w.add_key_value(key, val, t)
    w.add_key_value(f"{ARCH}.nextn_predict_layers", 1, GGUFValueType.UINT32)
    kept = 0
    for t in r.tensors:
        name = rename(t.name, n_layer)
        if name is None:
            continue
        data = np.asarray(t.data)
        if name.endswith("ffn_gate_inp_shexp.weight") and data.ndim == 2 and 1 in data.shape:
            data = data.reshape(-1)   # (n,1) → (n,)。F32 なので要素の並びは変わらない
        # 量子化テンソルは reader が (行, 行のバイト数) の形で返すので、writer に型だけ伝えれば形を復元する
        w.add_tensor(name, data, raw_dtype=t.tensor_type)
        kept += 1
    w.write_header_to_file()
    w.write_kv_data_to_file()
    w.write_tensors_to_file(progress=True)
    w.close()
    print(f"wrote {dst}: {kept} tensors, block_count {n_layer + 1}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])

"""本体 GGUF の MTP 層 (blk.<n>.*) だけを、別の GGUF の同じ層で置き換える。

投機デコードの下書きは MTP 層が作り、採否は本体の重みが決めるので、出力は本体のまま速度だけ上がる。
qwen3.6:35b では Ollama 版 (変換済み) の本体が unsloth の MTP 版より回答の質が高く、
一方で変換版の MTP 層は受理率 0% だった。そこで unsloth 版の MTP 層を移植する。

使い方: python tools/perf/graft_mtp.py <本体.gguf> <MTP 層を取る.gguf> <出力.gguf>
"""
from __future__ import annotations

import sys

from gguf import GGUFReader, GGUFValueType, GGUFWriter


def kv_copy(r: GGUFReader, w: GGUFWriter, arch: str) -> None:
    for key, f in r.fields.items():
        if key.startswith("GGUF.") or key == "general.architecture":
            continue
        t = f.types[0]
        if t == GGUFValueType.ARRAY:
            sub = f.types[1]
            val = ([bytes(f.parts[i]).decode("utf-8") for i in f.data] if sub == GGUFValueType.STRING
                   else [f.parts[i].tolist()[0] for i in f.data])
            w.add_key_value(key, val, t, sub_type=sub)
        elif t == GGUFValueType.STRING:
            w.add_key_value(key, bytes(f.parts[f.data[0]]).decode("utf-8"), t)
        else:
            w.add_key_value(key, f.parts[f.data[0]].tolist()[0], t)


def main(base: str, donor: str, dst: str) -> None:
    rb, rd = GGUFReader(base), GGUFReader(donor)
    arch = bytes(rb.fields["general.architecture"].parts[-1]).decode()
    n_layer = int(rb.fields[f"{arch}.block_count"].parts[-1][0])
    mtp = f"blk.{n_layer - 1}."
    donor_mtp = {t.name: t for t in rd.tensors if t.name.startswith(mtp)}
    base_mtp = {t.name for t in rb.tensors if t.name.startswith(mtp)}
    if not donor_mtp:
        raise SystemExit(f"{donor} に {mtp}* がありません")
    if missing := sorted(base_mtp - set(donor_mtp)):
        # 一部だけ置き換えると層が欠けたファイルになるので止める
        raise SystemExit(f"{donor} に足りない MTP テンソルがあります: {missing[:5]}")
    w = GGUFWriter(dst, arch)
    kv_copy(rb, w, arch)
    replaced = 0
    for t in rb.tensors:
        if t.name.startswith(mtp):
            continue
        w.add_tensor(t.name, t.data, raw_dtype=t.tensor_type)
    for name, t in donor_mtp.items():
        w.add_tensor(name, t.data, raw_dtype=t.tensor_type)
        replaced += 1
    w.write_header_to_file()
    w.write_kv_data_to_file()
    w.write_tensors_to_file(progress=True)
    w.close()
    print(f"wrote {dst}: MTP 層 {replaced} テンソルを {donor} から移植")


if __name__ == "__main__":
    main(*sys.argv[1:4])

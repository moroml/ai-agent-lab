"""チャットとエージェントを用途ごとに分け、用途ごとの最適設定を選ぶ。

models.yaml の categories.chat.profiles / categories.agent.profiles に用途を並べる。
判定は正規表現だけで行う (LLM に聞くと、その分だけ初回応答が遅れるため)。

  categories:
    chat:
      profiles:
        code: {label: コード, model: smart_fast, think: false, match: 'コード|python|...'}
        quick: {label: すばやく, model: gemma_fast}      # match の無いものは既定 (最後の受け皿)

用途ごとに model / think / temperature / num_predict / system (種類の system の後ろに足す) /
tools (ツールの使用) を持てる。model は並びで書くと、使える最初のものを選ぶ。
画像の添付がある会話は vision を持つ用途 (vision: true) を優先する。
"""
from __future__ import annotations

import re
from functools import lru_cache

_IMAGE_EXT = re.compile(r"\.(png|jpe?g|webp|gif|bmp)$", re.I)


@lru_cache(maxsize=128)
def _rx(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.I)


def _profiles(cat: dict) -> dict:
    return {k: v for k, v in (cat.get("profiles") or {}).items() if isinstance(v, dict)}


def pick(cat: dict, text: str, requested: str | None = None, has_image: bool = False) -> tuple[str | None, dict]:
    """(用途名, 用途の設定) を返す。用途が設定されていなければ (None, {})。

    requested が用途名ならそれを使う。auto/None なら、画像添付 → match の順に最初に当たった用途、
    どれにも当たらなければ default: true の用途 (無ければ match の無い最初の用途)。
    """
    profs = _profiles(cat)
    if not profs:
        return None, {}
    if requested and requested != "auto" and requested in profs:
        return requested, profs[requested]
    if has_image:
        for name, p in profs.items():
            if p.get("vision"):
                return name, p
    head = (text or "")[:4000]   # 長い貼り付けで正規表現が重くならないよう先頭だけ見る
    for name, p in profs.items():
        if p.get("match") and _rx(p["match"]).search(head):
            return name, p
    for name, p in profs.items():
        if p.get("default"):
            return name, p
    for name, p in profs.items():
        if not p.get("match") and not p.get("vision"):
            return name, p
    return None, {}


def models_of(profile: dict) -> list[str]:
    m = profile.get("model")
    if not m:
        return []
    return [m] if isinstance(m, str) else [x for x in m if x]


def has_image(names: list[str]) -> bool:
    return any(_IMAGE_EXT.search(n or "") for n in names)


def agent_intent(mode: str, task: str, code_rx: re.Pattern, reason_rx: re.Pattern,
                 heavy_rx: re.Pattern) -> str:
    """エージェントの用途: code (ツールで作る) / deep (難問) / reasoning / general。"""
    if mode in ("code", "swarm-code"):
        return "deep-code" if heavy_rx.search(task) else "code"
    if heavy_rx.search(task):
        return "deep"
    if code_rx.search(task):
        return "code"
    if reason_rx.search(task):
        return "reasoning"
    return "general"

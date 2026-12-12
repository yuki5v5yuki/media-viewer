"""自然順（数字を数として比べる）の並べ替えキー。

- 大文字小文字・全角半角・濁点の合成/分解（macOS の NFD）の違いを無視する
- 下線・空白・ハイフンなどの記号は比較から外す
  （chapter_001to016 と chapter113to151 が同じ土俵で比べられる）
- 数字は数として比べる（ゼロ埋めの有無に強い）
"""
from __future__ import annotations

import re
import unicodedata

_TOKEN = re.compile(r"(\d+)")
_SEP = re.compile(r"[\W_]+", re.UNICODE)


def natural_key(name: str):
    s = unicodedata.normalize("NFKC", name).casefold()
    parts = []
    for i, tok in enumerate(_TOKEN.split(s)):
        if i % 2:  # 数字
            parts.append((1, int(tok), ""))
        else:
            t = _SEP.sub("", tok)
            if t:
                parts.append((0, 0, t))
    # 完全に同じキーになったときのため、元の名前を最後に足す
    return (tuple(parts), s)


def has_number(name: str) -> bool:
    return bool(re.search(r"\d", unicodedata.normalize("NFKC", name)))


def folder_key(name: str):
    """フォルダ用: 番号の無いフォルダ（プロローグ等）を先頭にまとめる。"""
    return (1 if has_number(name) else 0, natural_key(name))


def file_key(name: str):
    """ファイル用: 拡張子を外して比べる（p2.jpg < p02b.jpg）。"""
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    return (natural_key(stem), ext.casefold())

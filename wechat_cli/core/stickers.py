"""本地表情包库：按文件名标签索引 stickers 目录。

目录默认 ~/.wechat-cli/stickers，可用环境变量 WECHAT_CLI_STICKERS 覆盖。
图片命名 `标签_任意名字.后缀`，没有下划线时整个文件名就是标签。
可选的 categories.json 把「场景标签」映射到多个细标签，例如：

    {"傲娇": ["傲娇", "嫌弃", "拒绝", "生气"]}

这套做法不依赖微信内置表情面板：选中的图片走普通图片发送链路。
"""

import json
import os
import random

STICKER_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")

DEFAULT_DIR = os.path.join(
    os.path.expanduser("~"), ".wechat-cli", "stickers"
)


def sticker_dir():
    return os.path.abspath(
        os.path.expanduser(
            os.environ.get("WECHAT_CLI_STICKERS") or DEFAULT_DIR
        )
    )


def load_stickers(folder=None):
    """扫描目录，返回 {标签: [图片路径, ...]}。"""
    folder = folder or sticker_dir()
    mapping = {}
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return mapping
    for name in names:
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            continue
        if os.path.splitext(name)[1].lower() not in STICKER_EXTS:
            continue
        stem = os.path.splitext(name)[0]
        tag = (stem.split("_", 1)[0] if "_" in stem else stem).strip()
        if not tag:
            continue
        mapping.setdefault(tag, []).append(path)
    return mapping


def load_categories(folder=None):
    """读取可选的 categories.json：{场景标签: [细标签, ...]}。"""
    folder = folder or sticker_dir()
    try:
        with open(os.path.join(folder, "categories.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, list)}


def _tag_matches(tag, key):
    return tag == key or tag in key or key in tag


def candidates(tag, mapping=None, categories=None):
    """返回标签对应的候选图片（去重、保持稳定顺序）。

    先做标签直接匹配（双向包含）；没有结果时按 categories.json 扩展：
    场景标签 -> 细标签，或反查某个细标签所属的场景。
    """
    mapping = load_stickers() if mapping is None else mapping
    categories = load_categories() if categories is None else categories
    tag = (tag or "").strip()
    if not tag:
        return []

    paths = []

    def add(values):
        for path in values:
            if path not in paths:
                paths.append(path)

    for key, values in mapping.items():
        if _tag_matches(tag, key):
            add(values)
    if paths:
        return paths

    for group, subs in categories.items():
        if _tag_matches(tag, group):
            for sub in subs:
                add(mapping.get(sub, []))
    if paths:
        return paths

    for group, subs in categories.items():
        if tag in subs:
            for sub in subs:
                add(mapping.get(sub, []))
    return paths


def pick(tag, mapping=None, categories=None, rng=None):
    """按标签随机选一张图片；没有匹配返回 None。"""
    paths = candidates(tag, mapping, categories)
    if not paths:
        return None
    return (rng or random).choice(paths)


def summary(folder=None):
    mapping = load_stickers(folder)
    return {
        "dir": folder or sticker_dir(),
        "total": sum(len(v) for v in mapping.values()),
        "tags": {k: len(v) for k, v in sorted(mapping.items())},
    }

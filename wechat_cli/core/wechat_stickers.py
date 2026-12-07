"""从微信本地数据导入自定义表情包。

微信把表情包的索引存在 SQLCipher 加密的 emoticon.db 里，表
kNonStoreEmoticonTable 每行有 md5、aes_key、cdn_url、thumb_url 等字段。
本地缓存文件（business/emoticon/Persist）本身也是加密的，格式不是常见的
AES 组合；但 cdn_url 直接返回明文原图（GIF/PNG），所以这里走：

  解密 emoticon.db → 读 md5 / caption / cdn_url → 下载原图 → 导入表情库

数据库密钥由 `wechat-cli init`（需要 root/CAP_SYS_PTRACE）提取。
下载失败时回退到 thumb_url。
"""

import json
import os
import platform
import re
import sqlite3
import urllib.request

from .config import KEYS_FILE, auto_detect_db_dir
from .db_cache import DBCache
from .key_utils import get_key_info, strip_key_metadata

_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_EMOTICON_DB_REL = os.path.join("emoticon", "emoticon.db")
_DEFAULT_TAG = "微信表情"

_IMAGE_MAGICS = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"RIFF", ".webp"),
)


def _db_dir():
    """优先用 init 写下的 db_dir，多账号时避免自动检测选错。"""
    try:
        from .config import load_config
        cfg = load_config()
        if cfg.get("db_dir"):
            return cfg["db_dir"]
    except Exception:
        pass
    return auto_detect_db_dir()


def _image_ext(data):
    for magic, ext in _IMAGE_MAGICS:
        if data.startswith(magic):
            if ext == ".webp" and data[8:12] != b"WEBP":
                continue
            return ext
    return None


def _clean_name(text, fallback=""):
    text = re.sub(r"[\r\n\t]+", " ", str(text or "")).strip()
    text = text.replace("_", "-").strip()
    if not text or len(text) > 24:
        return fallback
    return text


def _download(url, timeout=12):
    if not url.startswith(("http://", "https://")):
        raise ValueError("unsupported url")
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _existing_md5s(folder):
    found = set()
    try:
        names = os.listdir(folder)
    except OSError:
        return found
    for name in names:
        match = re.search(r"_([0-9a-f]{32})\.[^.]+$", name)
        if match:
            found.add(match.group(1))
    return found


def _collect_rows(con):
    """从表情数据库里收集 (md5, caption, urls)。"""
    tables = [
        row[0]
        for row in con.execute(
            "select name from sqlite_master where type='table'"
        )
    ]
    captions = {}
    if "kStoreEmoticonCaptionsTable" in tables:
        try:
            for md5, caption in con.execute(
                "select md5_, caption_ from kStoreEmoticonCaptionsTable"
            ):
                if md5 and caption:
                    captions[str(md5).lower()] = caption
        except sqlite3.DatabaseError:
            pass

    rows = []
    for table in tables:
        try:
            cols = [
                row[1]
                for row in con.execute(f'pragma table_info("{table}")')
            ]
        except sqlite3.DatabaseError:
            continue
        lower = {c.lower(): c for c in cols}
        md5_col = next(
            (lower[c] for c in lower if "md5" in c), None
        )
        url_cols = [
            lower[c] for c in ("cdn_url", "thumb_url") if c in lower
        ]
        if not md5_col or not url_cols:
            continue
        caption_col = lower.get("caption")
        try:
            data_rows = con.execute(f'select * from "{table}"').fetchall()
        except sqlite3.DatabaseError:
            continue
        for row in data_rows:
            raw_md5 = row[md5_col]
            md5_hex = (
                raw_md5.hex() if isinstance(raw_md5, bytes)
                else str(raw_md5 or "").strip().lower()
            )
            if not re.fullmatch(r"[0-9a-f]{32}", md5_hex):
                continue
            urls = []
            for col in url_cols:  # cdn_url 在前，优先原图
                url = row[col]
                if url:
                    urls.append(str(url))
            if not urls:
                continue
            caption = ""
            if caption_col:
                caption = row[caption_col] or ""
            caption = caption or captions.get(md5_hex, "")
            rows.append((md5_hex, caption, urls))
    return tables, rows


def _data_permission_hint():
    if platform.system() == "Darwin":
        return (
            "macOS 需要完全磁盘访问权限：系统设置 → 隐私与安全性 → "
            "完全磁盘访问权限，添加并勾选 /usr/bin/osascript"
            "（或运行命令的终端/sshd），然后重试。"
        )
    return "请检查微信数据目录的读取权限。"


def import_wechat_stickers(folder, tag=_DEFAULT_TAG, limit_output=20):
    """把微信本地表情包导入 folder。返回 (导入数, 跳过数, 诊断信息列表)。"""
    notes = []
    tag = _clean_name(tag, _DEFAULT_TAG) or _DEFAULT_TAG
    db_dir = _db_dir()
    if not db_dir:
        return 0, 0, ["没有找到微信数据目录"]
    if not os.path.exists(KEYS_FILE):
        notes = [
            "缺少数据库密钥（~/.wechat-cli/all_keys.json）。",
            "请先运行: sudo wechat-cli init",
        ]
        if platform.system() == "Darwin":
            notes.append(_data_permission_hint())
        return 0, 0, notes

    try:
        with open(KEYS_FILE, encoding="utf-8") as f:
            all_keys = strip_key_metadata(json.load(f))
    except (OSError, ValueError) as exc:
        return 0, 0, [f"读取密钥文件失败: {exc}"]

    rel_key = os.path.normpath(_EMOTICON_DB_REL)
    key_info = get_key_info(all_keys, rel_key) or get_key_info(
        all_keys, rel_key.replace(os.sep, "/")
    )
    if not key_info:
        return 0, 0, [
            "密钥文件里没有 emoticon.db 的密钥。",
            "请重新运行: sudo wechat-cli init --force",
        ]

    try:
        decrypted = DBCache(all_keys, db_dir).get(rel_key)
    except (PermissionError, OSError) as exc:
        return 0, 0, [
            f"无法读取微信数据（{exc}）。",
            _data_permission_hint(),
        ]
    if not decrypted:
        return 0, 0, ["解密 emoticon.db 失败（密钥不匹配或文件不可读）"]

    try:
        con = sqlite3.connect(decrypted)
        con.row_factory = sqlite3.Row
        tables, rows = _collect_rows(con)
    except sqlite3.DatabaseError as exc:
        return 0, 0, [f"打开解密后的数据库失败: {exc}"]
    finally:
        try:
            con.close()
        except Exception:
            pass

    notes.append(f"数据库表: {', '.join(tables)}")
    if not rows:
        notes.append("数据库里没有带下载地址的表情记录")
        return 0, 0, notes

    os.makedirs(folder, exist_ok=True)
    existing = _existing_md5s(folder)
    imported = skipped = 0
    failures = 0
    for md5_hex, caption, urls in rows:
        if md5_hex in existing:
            skipped += 1
            continue
        data = None
        for url in urls:
            try:
                data = _download(url)
                if data:
                    break
            except Exception:
                data = None
        if not data:
            failures += 1
            skipped += 1
            if failures <= 3:
                notes.append(f"下载失败: {md5_hex}")
            continue
        ext = _image_ext(data)
        if not ext:
            skipped += 1
            continue
        name = _clean_name(caption)
        stem = (
            f"{tag}_{name}_{md5_hex}"
            if name else f"{tag}_{md5_hex}"
        )
        target = os.path.join(folder, stem + ext)
        try:
            with open(target, "wb") as f:
                f.write(data)
        except OSError as exc:
            skipped += 1
            if failures <= 3:
                notes.append(f"写入失败: {exc}")
            continue
        imported += 1
        if imported <= limit_output:
            notes.append(f"导入: {os.path.basename(target)}")

    if imported > limit_output:
        notes.append(f"……其余 {imported - limit_output} 张省略")
    if imported == 0 and failures:
        notes.append("全部下载失败，请检查网络或表情链接是否过期")
    return imported, skipped, notes

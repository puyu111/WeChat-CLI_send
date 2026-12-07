"""send 命令 — 向微信会话发送文本、图片或本地表情包。

Linux 走 AT-SPI（微信必须用 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 启动）；
macOS 走 AppleScript / System Events（需要在系统设置里授予辅助功能权限）。
默认只预览；加 --yes 才真正发送。

已验证的链路：
  主窗口 frame「微信」→ 会话列表 GrabFocus → Home/方向键移动焦点
  → 空格打开会话 → 输入框 EditableText.SetTextContents
  → 输入框 GrabFocus → XTEST 回车发送
  → 发送按钮变回不可用（输入框已清空）视为成功

--sticker 从 ~/.wechat-cli/stickers 按文件名标签选图（见 core/stickers.py），
选中后走与 --image 相同的剪贴板发送链路。

图片走剪贴板：输入框 GrabFocus → xclip 写入 image/* 剪贴板
→ Ctrl+V 粘贴 → 回车发送。Unicode emoji 可以随文本一起发送。

微信内置表情面板（Alt+E）在无障碍树里能看到页签、搜索框和表情名，
但表情项只是不可聚焦、没有动作的 label；搜索框不接受程序化写入
（EditableText.InsertText 会让微信崩溃），消息输入框的内容也读不回来，
所以表情包搜索/选择无法可靠实现。

控件位置缓存到 ~/.cache/wechat-cli/send_paths.json：树没重建时直接用
对象路径（1-2 次调用校验）；重建后对象路径会变，但结构通常不变，
按「每层第几个子节点」的索引链重新定位只要几十毫秒；都失效才用
定向 BFS（找到即停，约 260 个节点）。目标聊天已经打开时直接跳过
选会话；需要切换时才按 Home/Down/空格，并用输入框名称（微信会把它
设为当前聊天名）确认切换成功。

注意：微信可能同时开着独立聊天窗口（frame 名是联系人名），所有操作
都限定在主窗口 frame 里，避免把消息写进独立窗口。
"""

import json
import os
import platform
import re
import shutil
import subprocess
import time

import click

from ..core import atspi, stickers
from ..core.atspi import AtspiError

_CACHE_FILE = os.path.expanduser("~/.cache/wechat-cli/send_paths.json")

_TRACE = bool(os.environ.get("WECHAT_CLI_SEND_TRACE"))
_T0 = time.time()


def _lap(tag):
    if _TRACE:
        click.echo(f"[trace] {tag}: {time.time() - _T0:.2f}s", err=True)

_SESSIONS = {"key": "sessions", "role": "list", "name": "会话"}
_INPUT = {"key": "input", "role": "text",
          "exclude_name_contains": "搜索", "editable": True}
_SEND = {"key": "send", "role": "push button", "name": "发送(S)"}


def _err(msg, code=2):
    click.echo(f"[!] {msg}", err=True)
    raise SystemExit(code)


def _xdotool(*args, timeout=4):
    try:
        return subprocess.run(
            ["xdotool", *args], capture_output=True, text=True, timeout=timeout
        )
    except (subprocess.TimeoutExpired, OSError):
        return None


def _window_geometry(wid):
    r = _xdotool("getwindowgeometry", "--shell", wid)
    if r is None or r.returncode != 0:
        return 0, 0
    width = height = 0
    for line in r.stdout.splitlines():
        if line.startswith("WIDTH="):
            width = int(line.split("=", 1)[1])
        elif line.startswith("HEIGHT="):
            height = int(line.split("=", 1)[1])
    return width, height


def _window_comm(wid):
    """窗口所属进程名；取不到返回空串。"""
    r = _xdotool("getwindowpid", wid)
    if r is None or r.returncode != 0 or not r.stdout.strip().isdigit():
        return ""
    try:
        with open(f"/proc/{r.stdout.strip()}/comm", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _x_focus():
    r = _xdotool("getwindowfocus")
    return r.stdout.strip() if r is not None and r.returncode == 0 else ""


def _focus_window(wid):
    """把 X 键盘焦点切到窗口；Wayland 下 windowactivate 常被拒绝，用
    XSetInputFocus（windowfocus）兜底。窗口最小化时先 map。成功返回 True。"""
    r = _xdotool("windowfocus", wid)
    if r is not None and r.returncode == 0 and _x_focus() == str(wid):
        return True
    _xdotool("windowmap", wid)
    _xdotool("windowfocus", wid)
    if _x_focus() == str(wid):
        return True
    _xdotool("windowactivate", "--sync", wid, timeout=2)
    return _x_focus() == str(wid)


def _ensure_focus(wid):
    if _x_focus() == str(wid):
        return True
    return _focus_window(wid)


def _activate_wechat(cache):
    """把微信主窗口切到前台，返回 (窗口 id, 之前的 X 焦点窗口 id)。

    优先用缓存里的窗口 id（同一个微信进程内不变）；只认主进程
    （comm=wechat）的大窗口，同名的 WeChatAppEx 子窗口不受窗口管理器管理。
    """
    prev = _x_focus()
    wid = str(cache.get("win") or "")
    if wid.isdigit() and _window_comm(wid).lower() in ("wechat", "weixin"):
        if _x_focus() == wid or _focus_window(wid):
            return wid, prev

    ids = []
    for args in (("search", "--name", "微信"), ("search", "--class", "wechat")):
        r = _xdotool(*args)
        if r is not None and r.returncode == 0:
            ids.extend(x for x in r.stdout.split() if x.isdigit())

    candidates = []
    for wid in dict.fromkeys(ids):
        if _window_comm(wid).lower() not in ("wechat", "weixin"):
            continue
        width, height = _window_geometry(wid)
        if width > 200 and height > 200:
            candidates.append((width * height, wid))
    if not candidates:
        raise AtspiError("找不到微信主窗口（xdotool）")
    candidates.sort(reverse=True)

    for _area, wid in candidates:
        if _focus_window(wid):
            return wid, prev
    raise AtspiError(
        "无法把键盘焦点切到微信窗口（Wayland 焦点限制）。"
        "请先点一下微信窗口，再重试。"
    )


def _restore_window(prev):
    """把 X 焦点还给调用前的窗口。Wayland 下物理键盘始终属于合成器聚焦的
    窗口（终端），X 焦点留在微信不会抢用户的键盘，还能让连续发送免去
    重新激活；X11 下则必须还回去，否则会抢走用户输入。"""
    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland":
        return
    if prev and prev.isdigit() and prev != _x_focus():
        _xdotool("windowfocus", prev)


def _press(key, wid):
    had_focus = _x_focus() == str(wid)
    if not _ensure_focus(wid):
        raise AtspiError("微信窗口没有拿到键盘焦点，已停止按键，避免输入到其他窗口")
    if not had_focus:
        # 刚重新激活窗口时给 Qt 一点时间处理 FocusIn，否则按键会被忽略
        time.sleep(0.15)
    r = _xdotool("key", "--clearmodifiers", key)
    if r is None or r.returncode != 0:
        raise AtspiError(f"按键失败: {key}")


def _first_line(name):
    # gdbus 会把换行转义成字面量 \n
    return re.split(r"\\n|\n", name, 1)[0].strip()


def _matches(name, target):
    first = _first_line(name)
    if not first:
        return False
    if first == target or first.casefold() == target.casefold():
        return True
    return (
        first.startswith(target + " ")
        or first.casefold().startswith(target.casefold() + " ")
    )


def _role_name(addr, bus, path):
    return (
        atspi.role(addr, bus, path),
        atspi.prop(addr, bus, path, atspi.A11Y, "Name"),
    )


def _valid_frame(addr, bus, path):
    role_name, name = _role_name(addr, bus, path)
    # 打开表情面板等弹窗后，主窗口的 a11y 名称会暂时/永久变成空串，
    # 但 X 窗口标题仍是「微信」；空名 frame 仍视为候选。
    return role_name == "frame" and name in ("微信", "")


def _valid_sessions(addr, bus, path):
    return _role_name(addr, bus, path) == ("list", "会话")


def _valid_send(addr, bus, path):
    return _role_name(addr, bus, path) == ("push button", "发送(S)")


def _valid_input(addr, bus, path):
    role_name, name = _role_name(addr, bus, path)
    if role_name != "text" or "搜索" in name:
        return False
    return bool(atspi.state(addr, bus, path) & atspi.STATE_EDITABLE)


def _main_frame_path(addr, bus, root):
    """微信可能同时开着独立聊天窗口（frame 名是联系人名）。所有操作都
    限定在主窗口 frame（名字为「微信」）里，避免写进独立窗口。

    打开表情面板等弹窗后主窗口的 a11y 名称可能变成空串，这时退而找
    包含「会话」列表的 frame（独立聊天窗口没有会话列表）。"""
    candidates = []
    for _child_bus, path in atspi.children(addr, bus, root):
        if atspi.role(addr, bus, path) != "frame":
            continue
        name = atspi.prop(addr, bus, path, atspi.A11Y, "Name")
        if name == "微信":
            return path
        candidates.append(path)
    for path in candidates:
        found, _visited = atspi.find_targets(
            addr, bus, path, [_SESSIONS], max_nodes=900
        )
        if "sessions" in found:
            return path
    return None


def _resolve_chain(addr, bus, root_path, chain):
    """按「每层第几个子节点」重新解析路径。控件树重建后对象路径会变，
    结构通常不变。"""
    path = root_path
    for index in chain:
        if not isinstance(index, int) or index < 0:
            return None
        kids = atspi.children(addr, bus, path)
        if index >= len(kids):
            return None
        path = kids[index][1]
    return path


def _cached_path(addr, bus, root_path, cache, key, valid):
    # 对象路径在树没重建时仍然有效，校验只需 1-2 次调用
    path = cache.get(key)
    if path and valid(addr, bus, path):
        return path
    chain = cache.get(key + "_chain")
    if not chain:
        return None
    path = _resolve_chain(addr, bus, root_path, chain)
    if path and valid(addr, bus, path):
        cache[key] = path
        return path
    return None


def _find_and_cache(addr, bus, root_path, targets, cache):
    """定向查找并把对象路径和每层子节点索引写回 cache。"""
    found, _visited = atspi.find_targets(addr, bus, root_path, targets)
    paths = {}
    for key, node in found.items():
        paths[key] = node["path"]
        cache[key] = node["path"]
        cache[key + "_chain"] = list(node["chain"])
    return paths


def _load_cache(bus):
    try:
        with open(_CACHE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if data.get("bus") == bus else {}


def _save_cache(bus, cache):
    try:
        os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
        with open(_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"bus": bus, **cache}, f)
    except OSError:
        pass


def _focused_index(addr, bus, items):
    """返回列表里当前持有焦点的那一项的索引；没有则 None。"""
    for index, (path, _name) in enumerate(items):
        if atspi.state(addr, bus, path) & atspi.STATE_FOCUSED:
            return index
    return None


def _focus_list_index(addr, bus, items, target_index, wid, max_steps=40):
    """用方向键把会话列表焦点移到目标项，每一步都读回焦点项再决定方向。

    原来按索引次数盲按 Down，丢一个键（或列表重排）就会打开错误的会话；
    这里每步校验，焦点项失效（None）就返回 False，由外层重新读列表重试。
    """
    current = _focused_index(addr, bus, items)
    if current is None:
        _press("Down", wid)
        time.sleep(0.15)
        current = _focused_index(addr, bus, items)
        if current is None:
            return False
    steps = 0
    while current != target_index and steps < max_steps:
        _press("Down" if current < target_index else "Up", wid)
        time.sleep(0.08)
        steps += 1
        current = _focused_index(addr, bus, items)
    return current == target_index


def _select_chat(addr, bus, session_list, target, wid, input_path, frame_path,
                 cache):
    """聚焦列表，Home + Down 到目标项，空格打开。

    会话列表会因新消息重排，索引随时可能失效，所以每次尝试都重新读列表。
    打开后用「输入框的可访问名称」确认打开的是目标聊天（微信会把当前
    聊天名放在输入框的 Name 里），比逐项扫描选中状态快得多，也保证
    接下来输入的是正确的会话。返回（可能已更新的）输入框路径。
    """
    deadline = time.time() + 12.0
    attempt = 0

    # 大多数情况下目标聊天就是上次打开的那个，直接跳过按键选择。
    if input_path:
        probe_until = time.time() + 0.5
        while time.time() < probe_until:
            title = atspi.prop(addr, bus, input_path, atspi.A11Y, "Name")
            if _matches(title, target):
                if _TRACE:
                    click.echo("[trace]   already open, skip selection", err=True)
                return input_path
            if title:
                break
            time.sleep(0.1)

    while time.time() < deadline:
        attempt += 1
        items = atspi.list_items(addr, bus, session_list["path"])
        matches = [
            (index, path, name)
            for index, (path, name) in enumerate(items)
            if _matches(name, target)
        ]
        if not matches:
            raise AtspiError(f"会话列表里找不到「{target}」")
        if len(matches) > 1:
            names = "；".join(_first_line(n) for _i, _p, n in matches)
            raise AtspiError(f"匹配到多个会话，请写得更精确：{names}")
        index, _path, _name = matches[0]

        _ensure_focus(wid)
        atspi.grab_focus(addr, bus, session_list["path"])
        time.sleep(0.4)
        if not (atspi.state(addr, bus, session_list["path"]) & atspi.STATE_FOCUSED):
            continue

        _press("Home", wid)
        time.sleep(0.2)
        if not _focus_list_index(addr, bus, items, index, wid):
            # 焦点没落到目标项（按键丢失或列表重排），重读列表再试
            if _TRACE:
                click.echo(
                    f"[trace]   attempt {attempt} focus mismatch", err=True
                )
            continue

        _press("space", wid)
        settle = time.time() + 1.5
        wrong_since = None
        titles = []
        while time.time() < settle:
            if input_path:
                role_now = atspi.role(addr, bus, input_path)
                if role_now != "text":
                    # 先按索引链重新解析（几十毫秒），失败再全量定向搜索
                    input_path = _cached_path(
                        addr, bus, frame_path, cache, "input", _valid_input
                    )
            if input_path is None:
                got = _find_and_cache(
                    addr, bus, frame_path, [_INPUT, _SEND], cache
                )
                input_path = got.get("input")
            title = (
                atspi.prop(addr, bus, input_path, atspi.A11Y, "Name")
                if input_path else ""
            )
            titles.append(title)
            if _matches(title, target):
                if _TRACE:
                    click.echo(
                        f"[trace]   select ok at attempt {attempt}, "
                        f"titles={titles[-6:]}", err=True
                    )
                return input_path
            if title:
                # 标题变成别的会话说明打开了错误的聊天；给 0.35s 宽限让
                # 标题完成切换，仍不对就立刻重试，不空等满 1.5s。
                if wrong_since is None:
                    wrong_since = time.time()
                elif time.time() - wrong_since > 0.35:
                    if _TRACE:
                        click.echo(
                            f"[trace]   attempt {attempt} opened {title!r}",
                            err=True,
                        )
                    break
            else:
                wrong_since = None
            time.sleep(0.1)
        else:
            if _TRACE:
                click.echo(
                    f"[trace]   attempt {attempt} timeout, "
                    f"titles={titles[-6:]}", err=True
                )
    raise AtspiError("没能选中目标会话（列表一直在刷新），请稍后重试")


def _settle_input(addr, bus, frame_path, input_path, target, cache, timeout=1.5):
    """会话切换后等控件树稳定，并确认输入框名称（即当前聊天名）是目标。
    返回可用的输入框路径；超时则返回最后一次解析到的路径（可能为 None）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if input_path:
            role_now = atspi.role(addr, bus, input_path)
            if role_now != "text":
                input_path = _cached_path(
                    addr, bus, frame_path, cache, "input", _valid_input
                )
        if input_path is None:
            got = _find_and_cache(
                addr, bus, frame_path, [_INPUT, _SEND], cache
            )
            input_path = got.get("input")
        title = (
            atspi.prop(addr, bus, input_path, atspi.A11Y, "Name")
            if input_path else ""
        )
        if input_path and _matches(title, target):
            return input_path
        time.sleep(0.1)
    return input_path


def _focus_input(addr, bus, path, wid, timeout=2.0):
    """把键盘焦点放进消息输入框；GrabFocus 需要窗口已激活，所以每轮
    先确保窗口焦点。刚重新激活窗口时要给 Qt 一点时间处理 FocusIn。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        had_focus = _x_focus() == str(wid)
        _ensure_focus(wid)
        if not had_focus:
            time.sleep(0.1)
        atspi.grab_focus(addr, bus, path)
        time.sleep(0.03)
        if atspi.state(addr, bus, path) & atspi.STATE_FOCUSED:
            return True
    return False


def _type_message(addr, bus, input_path, send_path, message):
    """把消息写进输入框，用发送按钮是否变为可用确认写入成功。"""
    button_was_enabled = bool(
        atspi.state(addr, bus, send_path) & atspi.STATE_ENABLED
    )
    ok = atspi.set_text(addr, bus, input_path, message)
    if not ok or "true" not in ok:
        raise AtspiError("消息没有写进输入框")
    if button_was_enabled:
        return
    deadline = time.time() + 0.5
    while time.time() < deadline:
        if atspi.state(addr, bus, send_path) & atspi.STATE_ENABLED:
            return
        time.sleep(0.02)
    atspi.set_text(addr, bus, input_path, "")
    raise AtspiError("消息没有写进输入框（发送按钮没有变为可用）")


_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}


def _image_mime(path):
    return _IMAGE_MIME.get(os.path.splitext(path)[1].lower())


def _set_clipboard_image(path, mime):
    """用 xclip 把图片放进剪贴板；xclip 会在后台驻留持有剪贴板。"""
    return subprocess.Popen(
        ["xclip", "-selection", "clipboard", "-t", mime, "-i", path],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _kill_clipboard(path):
    """结束持有本次剪贴板的 xclip；模式限定为 xclip，避免误杀命令行里
    也包含该路径的本进程。"""
    try:
        subprocess.run(
            ["pkill", "-f", "xclip.*" + re.escape(path)],
            capture_output=True, timeout=2,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass


def _clear_input(addr, bus, input_path, send_path, wid):
    """清空输入框（文本和图片附件都适用）。"""
    try:
        atspi.set_text(addr, bus, input_path, "")
    except Exception:
        pass
    time.sleep(0.05)
    if atspi.state(addr, bus, send_path) & atspi.STATE_ENABLED:
        # 图片附件用 SetTextContents 清不掉，改用全选 + 退格
        _focus_input(addr, bus, input_path, wid, timeout=0.6)
        _xdotool("key", "--clearmodifiers", "ctrl+a")
        _xdotool("key", "--clearmodifiers", "BackSpace")


def _paste_image(addr, bus, input_path, send_path, wid, path):
    """把图片粘贴进输入框，发送按钮变为可用即成功。"""
    mime = _image_mime(path)
    if not mime:
        raise AtspiError(
            f"不支持的图片格式: {os.path.splitext(path)[1]}"
            "（支持 png/jpg/jpeg/gif/webp/bmp）"
        )
    _set_clipboard_image(path, mime)
    try:
        # 偶尔 Ctrl+V 会因焦点尚未稳定而丢失，重试一次再判定失败
        for attempt in range(2):
            time.sleep(0.2 if attempt == 0 else 0.1)
            _focus_input(addr, bus, input_path, wid, timeout=0.6)
            _press("ctrl+v", wid)
            deadline = time.time() + 1.5
            while time.time() < deadline:
                if atspi.state(addr, bus, send_path) & atspi.STATE_ENABLED:
                    return
                time.sleep(0.05)
        _clear_input(addr, bus, input_path, send_path, wid)
        raise AtspiError("图片没有粘贴进输入框（发送按钮没有变为可用）")
    finally:
        _kill_clipboard(path)


def _verify_sent(addr, bus, frame_path, send_path, cache):
    """确认发送：微信发送后会把输入框清空（发送按钮变回不可用）。

    直接轮询发送按钮的状态（每次一次 D-Bus 调用），路径失效时才定向重找。
    返回 (是否确认, 最新的发送按钮路径)。
    """
    deadline = time.time() + 3.0
    while True:
        ok, bits = atspi.state_ok(addr, bus, send_path)
        if ok and not (bits & atspi.STATE_ENABLED):
            return True, send_path
        if not ok:
            got = _find_and_cache(addr, bus, frame_path, [_SEND], cache)
            if "send" in got:
                send_path = got["send"]
        if time.time() > deadline:
            return False, send_path
        time.sleep(0.05)


def _emit(result, fmt):
    if fmt == "text":
        if result.get("kind") == "sticker":
            body = (
                f"[表情包:{result.get('sticker')}] "
                f"{os.path.basename(result['image'])}"
            )
        elif result.get("kind") == "image":
            body = f"[图片] {result['image']}"
        else:
            body = result.get("message") or ""
        if result.get("preview"):
            click.echo(
                f"[预览] 将发送给「{result['chat']}」: {body}"
                f"\n加 --yes 才会真正发送。"
            )
        else:
            status = "已发送" if result.get("verified") else "已按回车，未确认"
            click.echo(f"[{status}] 「{result['chat']}」: {body}")
    else:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))


def _send_macos(target, message, image_path, sticker_tag, kind, sending, fmt):
    """macOS 分支：预览直接输出；发送走 AppleScript/辅助功能。"""
    from ..core import macos_ui

    if not sending:
        _emit({
            "chat": target,
            "matched": target,
            "kind": kind,
            "sticker": sticker_tag or None,
            "message": message,
            "image": image_path,
            "preview": True,
            "sent": False,
            "note": "加 --yes 才会真正发送；macOS 需要辅助功能权限",
            "method": "macos",
        }, fmt)
        return

    try:
        verified = macos_ui.send(
            target, message=message, image_path=image_path
        )
    except macos_ui.MacOSError as exc:
        _err(str(exc), 4)

    _emit({
        "chat": target,
        "matched": target,
        "kind": kind,
        "sticker": sticker_tag or None,
        "message": message,
        "image": image_path,
        "preview": False,
        "sent": True,
        "verified": verified,
        "method": "macos",
    }, fmt)
    if not verified:
        click.echo(
            "[!] 已发送，但没确认到输入框清空，请到微信里人工核对。",
            err=True,
        )


@click.command("send")
@click.argument("chat_name", required=False)
@click.argument("message", required=False)
@click.option("--image", "image_path", default=None,
              help="发送图片文件（png/jpg/jpeg/gif/webp/bmp，走剪贴板粘贴）")
@click.option("--sticker", "sticker_tag", default=None,
              help="从本地表情包库按标签随机发一张（如 开心）")
@click.option("--yes", is_flag=True, help="真正发送；不加只预览")
@click.option("--dry-run", is_flag=True, help="只预览，不发送")
@click.option("--probe", is_flag=True,
              help="macOS：打印微信无障碍树（调试选择器用）")
@click.option("--format", "fmt", default="json",
              type=click.Choice(["json", "text"]), help="输出格式")
def send(chat_name, message, yes, dry_run, fmt, image_path, sticker_tag,
         probe):
    """向最近会话里的聊天发送文本、图片或本地表情包

    \b
    Linux：微信需用 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 启动（AT-SPI）。
    macOS：需要在「系统设置 → 隐私与安全性 → 辅助功能」里允许 osascript。
    表情包图片放在 ~/.wechat-cli/stickers/，命名为 标签_任意名字.png。
    示例:
      wechat-cli send "文件传输助手" "测试"                # 预览
      wechat-cli send "文件传输助手" "测试" --yes          # 发送文本
      wechat-cli send "文件传输助手" --image a.png --yes   # 发送图片
      wechat-cli send "文件传输助手" --sticker 开心 --yes  # 随机发一张表情包
      wechat-cli send --probe                              # macOS 调试
    """
    system = platform.system()
    if probe:
        if system != "Darwin":
            _err("--probe 仅 macOS 可用")
        from ..core import macos_ui
        try:
            macos_ui.require_accessibility()
            click.echo(macos_ui.dump_tree())
        except macos_ui.MacOSError as exc:
            _err(str(exc))
        return

    if system not in ("Linux", "Darwin"):
        _err("send 目前支持 Linux（AT-SPI）和 macOS（辅助功能）；"
             "Windows 尚未实现")

    target = (chat_name or "").strip()
    message = (message or "").strip()
    sticker_tag = (sticker_tag or "").strip()
    if not target:
        _err("会话名不能为空")

    kind = "text"
    if sticker_tag:
        if message or image_path:
            _err("文本、图片、表情包三选一（message / --image / --sticker）")
        image_path = stickers.pick(sticker_tag)
        if not image_path:
            info = stickers.summary()
            if not info["tags"]:
                _err(
                    f"本地表情包库是空的。把图片放进 {info['dir']}，"
                    "命名为 标签_任意名字.png（如 开心_01.png）"
                )
            _err(
                f"没有标签「{sticker_tag}」的表情包。"
                f"可用标签：{', '.join(info['tags'])}"
            )
        kind = "sticker"
    elif image_path:
        image_path = os.path.abspath(os.path.expanduser(image_path))
        if message:
            _err("文本和图片请分开发送（message 与 --image 二选一）")
        if not os.path.isfile(image_path):
            _err(f"图片不存在: {image_path}")
        if not _image_mime(image_path):
            _err("--image 只支持 png/jpg/jpeg/gif/webp/bmp")
        kind = "image"
    elif not message:
        _err("需要提供消息文本、--image 或 --sticker")
    if message and ("\n" in message or "\r" in message):
        _err("暂不支持多行消息")

    sending = bool(yes and not dry_run)

    if system == "Darwin":
        _send_macos(
            target, message, image_path, sticker_tag, kind, sending, fmt
        )
        return

    try:
        atspi.require_tools(extra=("xclip",) if image_path else ())
    except AtspiError as exc:
        _err(str(exc))

    addr = atspi.bus_address()
    if not addr:
        _err("无障碍总线不可用（org.a11y.Bus 没有返回地址）")

    app = atspi.find_wechat_app(addr)
    if app is None:
        _err(
            "微信没有注册到 AT-SPI。\n"
            "    请退出微信后这样重启，再重试：\n"
            "      QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 /opt/wechat/wechat &"
        )
    bus, root, _app_name = app

    # 缓存的是「每层第几个子节点」的索引链，控件树重建后仍能毫秒级重定位。
    cache = _load_cache(bus)

    wechat_win = prev_win = ""
    if sending:
        try:
            wechat_win, prev_win = _activate_wechat(cache)
        except AtspiError as exc:
            _err(str(exc))
    _lap("activate")

    frame_path = _cached_path(addr, bus, root, cache, "frame", _valid_frame)
    if frame_path is None:
        frame_path = _main_frame_path(addr, bus, root)
        if frame_path is None:
            _err("没找到微信主窗口（无障碍树里没有名为「微信」的 frame）")
        cache["frame"] = frame_path
        for idx, (_b, path) in enumerate(atspi.children(addr, bus, root)):
            if path == frame_path:
                cache["frame_chain"] = [idx]
                break

    sessions_path = _cached_path(
        addr, bus, frame_path, cache, "sessions", _valid_sessions
    )
    if sessions_path is None:
        # 发送时顺带把输入框/发送按钮一起找到，冷启动只需一次定向遍历
        targets = [_SESSIONS, _INPUT, _SEND] if sending else [_SESSIONS]
        got = _find_and_cache(addr, bus, frame_path, targets, cache)
        sessions_path = got.get("sessions")
        if sessions_path is None:
            _err("没找到会话列表；请把微信切到「聊天」页再试")
    _lap("paths")

    try:
        session_list = {"path": sessions_path}
        items = atspi.list_items(addr, bus, session_list["path"])
        matches = [
            (index, path, name)
            for index, (path, name) in enumerate(items)
            if _matches(name, target)
        ]
        if not matches:
            _err(
                f"最近会话列表里没有「{target}」。send 原型只支持会话列表里的聊天；"
                "可以先在微信里打开一次该聊天再试。",
                3,
            )
        if len(matches) > 1:
            names = "；".join(_first_line(name) for _i, _p, name in matches)
            _err(f"匹配到多个会话，请写得更精确：{names}", 3)

        index, item_path, item_name = matches[0]

        if not sending:
            _emit({
                "chat": target,
                "matched": _first_line(item_name),
                "kind": kind,
                "sticker": sticker_tag or None,
                "message": message,
                "image": image_path,
                "preview": True,
                "sent": False,
                "note": "加 --yes 才会真正发送",
                "method": "atspi",
            }, fmt)
            return

        input_path = _cached_path(
            addr, bus, frame_path, cache, "input", _valid_input
        )
        send_path = _cached_path(
            addr, bus, frame_path, cache, "send", _valid_send
        )
        if input_path is None or send_path is None:
            got = _find_and_cache(
                addr, bus, frame_path, [_INPUT, _SEND], cache
            )
            input_path = input_path or got.get("input")
            send_path = send_path or got.get("send")

        try:
            input_path = _select_chat(
                addr, bus, session_list, target, wechat_win,
                input_path, frame_path, cache,
            )
        except AtspiError as exc:
            _err(str(exc), 4)
        _lap("select")

        # 会话切换后控件树会重建：等它稳定，并用输入框名称确认是目标聊天。
        time.sleep(0.15)
        input_path = _settle_input(
            addr, bus, frame_path, input_path, target, cache
        )
        send_path = _cached_path(
            addr, bus, frame_path, cache, "send", _valid_send
        )
        if send_path is None:
            got = _find_and_cache(addr, bus, frame_path, [_SEND], cache)
            send_path = got.get("send")
        if not input_path or not send_path:
            _err("会话切换后找不到消息输入框或发送按钮", 4)

        if image_path:
            if not _focus_input(addr, bus, input_path, wechat_win):
                _err("消息输入框没有获得键盘焦点，已停止（未发送）", 4)
            try:
                _paste_image(
                    addr, bus, input_path, send_path, wechat_win, image_path
                )
            except AtspiError as exc:
                _err(str(exc), 4)
        else:
            try:
                _type_message(addr, bus, input_path, send_path, message)
            except AtspiError as exc:
                _err(str(exc), 4)
            if not _focus_input(addr, bus, input_path, wechat_win):
                _clear_input(addr, bus, input_path, send_path, wechat_win)
                _err("消息输入框没有获得键盘焦点，已停止（未发送）", 4)
        _lap("compose")

        title = atspi.prop(addr, bus, input_path, atspi.A11Y, "Name")
        if title and not _matches(title, target):
            _clear_input(addr, bus, input_path, send_path, wechat_win)
            _err(f"发送前发现当前会话变成了「{title}」，已取消（未发送）", 4)

        try:
            _press("Return", wechat_win)
            verified, send_path = _verify_sent(
                addr, bus, frame_path, send_path, cache
            )
            if not verified:
                # 第一次回车偶尔会因焦点未稳而丢失，重新聚焦再试一次
                _focus_input(
                    addr, bus, input_path, wechat_win, timeout=0.6
                )
                _press("Return", wechat_win)
                verified, send_path = _verify_sent(
                    addr, bus, frame_path, send_path, cache
                )
        except AtspiError as exc:
            _clear_input(addr, bus, input_path, send_path, wechat_win)
            _err(str(exc), 4)
        _lap("verify")

        if not verified:
            _clear_input(addr, bus, input_path, send_path, wechat_win)
            click.echo(
                "[!] 已按回车，但没确认到发送结果（输入框没有清空）；"
                "已清空输入框，请到微信里人工核对。",
                err=True,
            )

        _emit({
            "chat": target,
            "matched": _first_line(item_name),
            "kind": kind,
            "sticker": sticker_tag or None,
            "message": message,
            "image": image_path,
            "preview": False,
            "sent": True,
            "verified": verified,
            "method": "atspi",
        }, fmt)
    finally:
        if sending:
            _restore_window(prev_win)
            if wechat_win:
                cache["win"] = wechat_win
            _save_cache(bus, cache)

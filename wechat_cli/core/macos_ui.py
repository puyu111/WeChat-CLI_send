"""macOS 发送后端 — 通过 AppleScript / System Events 驱动微信。

macOS 的自动化受 TCC 权限控制，程序无法自行授予：

  系统设置 → 隐私与安全性 → 辅助功能
      添加并勾选 /usr/bin/osascript（或运行本命令的终端/sshd）
  系统设置 → 隐私与安全性 → 完全磁盘访问权限
      读取微信数据（init、表情导入）时需要同样的授权

发送流程：激活微信 → 搜索框选会话 → 确认聊天标题 → 粘贴内容
→ 点发送按钮（找不到就回车）→ 用输入框清空确认发送成功。
任何一步无法确认都会停止，不盲发。
"""

import json
import os
import shutil
import subprocess
import tempfile
import time


class MacOSError(RuntimeError):
    """macOS 自动化不可用或操作失败。"""


def _run(script, timeout=15):
    try:
        return subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise MacOSError(f"osascript 执行失败: {exc}")


def _esc(text):
    return str(text).replace("\\", "\\\\").replace('"', '\\"')


def _require(script, timeout=15):
    r = _run(script, timeout)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        if (
            "-1719" in err or "-1728" in err
            or "assistive access" in err
            or "辅助访问" in err
        ):
            raise MacOSError(permission_help())
        raise MacOSError(err or "AppleScript 执行失败")
    return (r.stdout or "").strip()


def accessibility_ok():
    # 只调用 System Events 本身不足以判断：访问微信窗口才会触发 TCC 检查
    r = _run(
        'tell application "System Events" to tell process "WeChat" '
        'to get name of windows',
        timeout=8,
    )
    return r.returncode == 0


def permission_help():
    return (
        "macOS 需要辅助功能权限（无法由程序自动授予）：\n"
        "  系统设置 → 隐私与安全性 → 辅助功能\n"
        "  添加并勾选 /usr/bin/osascript（或运行本命令的终端/sshd）\n"
        "读取微信数据（init、表情导入）还需要：\n"
        "  系统设置 → 隐私与安全性 → 完全磁盘访问权限\n"
        "  添加同样的程序\n"
        "修改权限后重新运行命令（必要时重开终端）。"
    )


def require_accessibility():
    if not accessibility_ok():
        raise MacOSError(permission_help())


def activate():
    r = _run('tell application "WeChat" to activate', timeout=8)
    if r.returncode != 0:
        raise MacOSError(
            "无法激活微信: " + (r.stderr or r.stdout).strip()
        )
    time.sleep(0.6)


def _keystroke(key, cmd=False):
    mods = " using command down" if cmd else ""
    _require(
        f'tell application "System Events" to keystroke "{_esc(key)}"{mods}',
        timeout=8,
    )


def _key_code(code):
    _require(
        f'tell application "System Events" to key code {int(code)}',
        timeout=8,
    )


def _set_clipboard_text(text):
    _require(f'set the clipboard to "{_esc(text)}"', timeout=8)


def _set_clipboard_png(path):
    _require(
        'set the clipboard to (read (POSIX file "'
        + _esc(path) + '") as «class PNGf»)',
        timeout=10,
    )


_SEARCH_FIELD_SCRIPT = '''
tell application "System Events" to tell process "WeChat"
  set target to missing value
  repeat with e in entire contents of window 1
    try
      if role of e is "AXTextField" then
        set ph to ""
        try
          set ph to (value of attribute "AXPlaceholderValue" of e) as text
        end try
        if ph contains "搜索" or ph contains "Search" then
          set target to e
          exit repeat
        end if
      end if
    end try
  end repeat
  if target is missing value then return "NO_SEARCH_FIELD"
  set focused of target to true
  set value of target to "{chat}"
  return "OK"
end tell
'''

_CHAT_VISIBLE_SCRIPT = '''
tell application "System Events" to tell process "WeChat"
  repeat with e in entire contents of window 1
    try
      if role of e is "AXStaticText" then
        set v to (value of e) as text
        if v contains "{chat}" then
          set pos to position of e
          if (item 2 of pos) < 280 then return "OK"
        end if
      end if
    end try
  end repeat
  return "NOT_FOUND"
end tell
'''

_TEXTAREA_SCRIPT = '''
tell application "System Events" to tell process "WeChat"
  set target to missing value
  set maxw to 0
  repeat with e in entire contents of window 1
    try
      if role of e is "AXTextArea" then
        set s to size of e
        if (item 1 of s) > maxw then
          set maxw to item 1 of s
          set target to e
        end if
      end if
    end try
  end repeat
  if target is missing value then return "NO_TEXTAREA"
  {action}
end tell
'''

_SEND_BUTTON_SCRIPT = '''
tell application "System Events" to tell process "WeChat"
  set target to missing value
  repeat with e in entire contents of window 1
    try
      if role of e is "AXButton" then
        set n to ""
        set d to ""
        try
          set n to (name of e) as text
        end try
        try
          set d to (description of e) as text
        end try
        if n contains "发送" or d contains "发送" or n contains "Send" or d contains "Send" then
          set target to e
          exit repeat
        end if
      end if
    end try
  end repeat
  if target is missing value then return "NO_BUTTON"
  {action}
end tell
'''


def _focus_textarea():
    script = _TEXTAREA_SCRIPT.format(
        action='set focused of target to true\n  return "OK"'
    )
    return _require(script, timeout=20) == "OK"


def _textarea_value():
    script = _TEXTAREA_SCRIPT.format(
        action='return (value of target) as text'
    )
    return _require(script, timeout=20)


def _send_button_state():
    script = _SEND_BUTTON_SCRIPT.format(
        action='return (enabled of target) as text'
    )
    return _require(script, timeout=20)


def _press_send():
    script = _SEND_BUTTON_SCRIPT.format(
        action='perform action "AXPress" of target\n  return "OK"'
    )
    return _require(script, timeout=20) == "OK"


def _wait_send_enabled(timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if _send_button_state() == "true":
                return True
        except MacOSError:
            return False
        time.sleep(0.15)
    return False


def _clear_input():
    try:
        if _focus_textarea():
            _keystroke("a", cmd=True)
            _key_code(51)  # Backspace
    except MacOSError:
        pass


def _to_png(path):
    """把图片转成 PNG 供剪贴板使用；GIF 取第一帧。"""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".png":
        return path, None
    if not shutil.which("sips"):
        raise MacOSError("缺少 sips，无法转换图片")
    tmp = os.path.join(
        tempfile.gettempdir(),
        f"wechat-cli-{os.getpid()}.png",
    )
    r = subprocess.run(
        ["sips", "-s", "format", "png", path, "--out", tmp],
        capture_output=True, text=True, timeout=20,
    )
    if r.returncode != 0 or not os.path.exists(tmp):
        raise MacOSError(
            "图片转换失败: " + (r.stderr or r.stdout or "").strip()
        )
    return tmp, tmp


def select_chat(chat):
    script = _SEARCH_FIELD_SCRIPT.format(chat=_esc(chat))
    if _require(script, timeout=25) != "OK":
        raise MacOSError("没有找到微信搜索框，无法选择会话")
    time.sleep(0.5)
    _key_code(36)  # Return，打开搜索结果第一项
    time.sleep(1.2)
    if _require(
        _CHAT_VISIBLE_SCRIPT.format(chat=_esc(chat)), timeout=25
    ) != "OK":
        raise MacOSError(
            f"无法确认已打开「{chat}」，已停止（未发送）"
        )


def send(chat, message=None, image_path=None):
    """发送文本或图片；返回是否确认发送成功。"""
    require_accessibility()
    activate()
    select_chat(chat)

    if not _focus_textarea():
        raise MacOSError("没有找到消息输入框，已停止（未发送）")

    tmp_png = None
    try:
        if image_path:
            png, tmp_png = _to_png(image_path)
            _set_clipboard_png(png)
            _keystroke("v", cmd=True)
        else:
            _set_clipboard_text(message)
            _keystroke("v", cmd=True)
    finally:
        if tmp_png and os.path.exists(tmp_png):
            try:
                os.remove(tmp_png)
            except OSError:
                pass

    if message:
        value = _textarea_value()
        if message not in value:
            _clear_input()
            raise MacOSError("消息没有进入输入框，已停止（未发送）")

    if not _wait_send_enabled():
        _clear_input()
        raise MacOSError("发送按钮没有变为可用，已停止（未发送）")

    if not _press_send():
        _key_code(36)  # 兜底：回车发送
    time.sleep(0.6)

    for _ in range(20):
        value = _textarea_value()
        if value in ("", "NO_TEXTAREA"):
            return True
        time.sleep(0.15)
    return False


def dump_tree(timeout=60):
    """打印微信窗口的无障碍树，便于调试选择器。"""
    require_accessibility()
    activate()
    script = '''
tell application "System Events" to tell process "WeChat"
  set out to ""
  repeat with e in entire contents of window 1
    try
      set r to (role of e) as text
      set n to ""
      set d to ""
      try
        set n to (name of e) as text
      end try
      try
        set d to (description of e) as text
      end try
      set out to out & r & "|" & n & "|" & d & linefeed
    end try
  end repeat
  return out
end tell
'''
    return _require(script, timeout=timeout)

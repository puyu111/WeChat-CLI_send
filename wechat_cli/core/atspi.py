"""Linux AT-SPI 无障碍接口封装。

只依赖系统里的 gdbus（glib2），不引入第三方 Python 依赖。
所有函数都是同步的；单次 D-Bus 调用带超时，失败返回空值。
"""

import re
import shutil
import subprocess

A11Y = "org.a11y.atspi.Accessible"

# AT-SPI StateType 位（只列出用到的）
STATE_EDITABLE = 1 << 7
STATE_ENABLED = 1 << 8
STATE_FOCUSED = 1 << 12
STATE_SELECTED = 1 << 23
STATE_SHOWING = 1 << 25


class AtspiError(RuntimeError):
    """无障碍接口不可用或操作失败。"""


def require_tools(extra=()):
    missing = [
        name for name in ("gdbus", "xdotool", *extra) if not shutil.which(name)
    ]
    if missing:
        raise AtspiError(
            "缺少命令: " + ", ".join(missing)
            + "。send 依赖 gdbus（glib2）、xdotool（X11 按键注入），"
            "发图片还需要 xclip（剪贴板）。"
        )


def _run(cmd, timeout=3.0):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None


def bus_address():
    r = _run([
        "gdbus", "call", "--session",
        "--dest", "org.a11y.Bus", "--object-path", "/org/a11y/bus",
        "--method", "org.a11y.Bus.GetAddress",
    ])
    if r is None or r.returncode != 0:
        return None
    m = re.search(r"'(unix:[^']+)'", r.stdout)
    return m.group(1) if m else None


def call(addr, dest, path, method, *args, timeout=2.5):
    cmd = [
        "gdbus", "call", "--address", addr,
        "--dest", dest, "--object-path", path, "--method", method, *args,
    ]
    r = _run(cmd, timeout=timeout)
    if r is None or r.returncode != 0:
        return ""
    return r.stdout.strip()


def _parse_str(out):
    if not out:
        return ""
    m = re.search(r"<'(.*?)'>", out, re.S)
    if m:
        return m.group(1)
    m = re.search(r"^\('(.*?)',?\)$", out, re.S)
    if m:
        return m.group(1)
    m = re.search(r"'((?:[^'\\]|\\.)*)'", out, re.S)
    return m.group(1) if m else ""


def prop(addr, dest, path, iface, name, timeout=2.5):
    return _parse_str(call(
        addr, dest, path,
        "org.freedesktop.DBus.Properties.Get", iface, name,
        timeout=timeout,
    ))


def role(addr, dest, path, timeout=2.5):
    return _parse_str(call(addr, dest, path, A11Y + ".GetRoleName", timeout=timeout))


def children(addr, dest, path, timeout=2.5):
    out = call(addr, dest, path, A11Y + ".GetChildren", timeout=timeout)
    return re.findall(r"\('(:[\d.]+)',\s*(?:objectpath\s*)?'([^']+)'\)", out)


def state(addr, dest, path, timeout=2.5):
    out = call(addr, dest, path, A11Y + ".GetState", timeout=timeout)
    vals = [int(x) for x in re.findall(r"uint32\s+(\d+)", out)]
    return vals[0] if vals else 0


def state_ok(addr, dest, path, timeout=2.5):
    """返回 (调用是否成功, 状态位)。路径失效时第一项为 False，
    用来区分「控件不可用」和「路径已过期」。"""
    out = call(addr, dest, path, A11Y + ".GetState", timeout=timeout)
    vals = [int(x) for x in re.findall(r"uint32\s+(\d+)", out)]
    if not vals:
        return False, 0
    return True, vals[0]


def extents(addr, dest, path, timeout=2.5):
    out = call(addr, dest, path, "org.a11y.atspi.Component.GetExtents", "0",
               timeout=timeout)
    m = re.search(r"\(\(\s*(-?\d+),\s*(-?\d+),\s*(-?\d+),\s*(-?\d+)\s*\)\)", out)
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0, 0)


def actions(addr, dest, path, timeout=2.5):
    return call(addr, dest, path, "org.a11y.atspi.Action.GetActions",
                timeout=timeout)


def do_action(addr, dest, path, index=0, timeout=2.5):
    return call(addr, dest, path, "org.a11y.atspi.Action.DoAction", str(index),
                timeout=timeout)


def grab_focus(addr, dest, path, timeout=2.5):
    return call(addr, dest, path, "org.a11y.atspi.Component.GrabFocus",
                timeout=timeout)


def set_text(addr, dest, path, text, timeout=2.5):
    return call(addr, dest, path, "org.a11y.atspi.EditableText.SetTextContents",
                text, timeout=timeout)


def find_wechat_app(addr):
    """返回 (bus, root_path, name) 或 None。"""
    out = call(addr, "org.a11y.atspi.Registry",
               "/org/a11y/atspi/accessible/root", A11Y + ".GetChildren",
               timeout=5.0)
    candidates = []
    for bus, path in re.findall(r"\('(:[\d.]+)',\s*(?:objectpath\s*)?'([^']+)'\)", out):
        name = prop(addr, bus, path, A11Y, "Name")
        if not name:
            continue
        low = name.lower()
        if "wechatappex" in low:
            continue
        if "wechat" in low or "weixin" in low or "微信" in name:
            toolkit = prop(addr, bus, path, "org.a11y.atspi.Application",
                           "ToolkitName")
            candidates.append((bus, path, name, toolkit))
    if not candidates:
        return None
    # 优先 Qt 主进程
    for bus, path, name, toolkit in candidates:
        if (toolkit or "").lower() == "qt":
            return bus, path, name
    bus, path, name, _ = candidates[0]
    return bus, path, name


def walk(addr, bus, root_path, max_nodes=1600, max_depth=30):
    """BFS 遍历控件树，返回 [{'path','role','name','depth'}, ...]。"""
    from collections import deque

    queue = deque([(root_path, 0)])
    seen = set()
    nodes = []
    while queue and len(nodes) < max_nodes:
        path, depth = queue.popleft()
        if path in seen or depth > max_depth:
            continue
        seen.add(path)
        nodes.append({
            "path": path,
            "role": role(addr, bus, path),
            "name": prop(addr, bus, path, A11Y, "Name"),
            "depth": depth,
        })
        for _child_bus, child_path in children(addr, bus, path):
            if child_path not in seen:
                queue.append((child_path, depth + 1))
    return nodes


def find_targets(addr, bus, root_path, targets, max_nodes=2500, max_depth=40):
    """定向 BFS：找到所有目标即停，返回 ({key: node}, 访问节点数)。

    target 是 dict，字段：
      key                   结果字典的键
      role                  角色名（必填）
      name                  可选的精确名称
      exclude_name_contains 可选的排除词（名称包含它就不匹配）
      editable              可选，要求 STATE_EDITABLE

    node 里除了 path 还带 chain —— 从 root_path 开始每层第几个子节点。
    控件树重建后对象路径会变，但结构通常不变，用 chain 可以毫秒级重新定位。
    """
    from collections import deque

    queue = deque([(root_path, 0, ())])
    seen = set()
    remaining = list(targets)
    found = {}
    visited = 0
    while queue and remaining and visited < max_nodes:
        path, depth, chain = queue.popleft()
        if path in seen or depth > max_depth:
            continue
        seen.add(path)
        visited += 1
        role_name = role(addr, bus, path)
        candidates = [t for t in remaining if t["role"] == role_name]
        if candidates:
            node_name = prop(addr, bus, path, A11Y, "Name")
            for target in list(candidates):
                if target.get("name") is not None and node_name != target["name"]:
                    continue
                exclude = target.get("exclude_name_contains")
                if exclude and exclude in node_name:
                    continue
                if target.get("editable") and not (
                    state(addr, bus, path) & STATE_EDITABLE
                ):
                    continue
                found[target["key"]] = {
                    "path": path, "role": role_name, "name": node_name,
                    "depth": depth, "chain": chain,
                }
                remaining.remove(target)
        for index, (_child_bus, child_path) in enumerate(
            children(addr, bus, path)
        ):
            if child_path not in seen:
                queue.append((child_path, depth + 1, chain + (index,)))
    return found, visited


def find(nodes, role_name=None, name=None, name_contains=None):
    result = []
    for node in nodes:
        if role_name is not None and node["role"] != role_name:
            continue
        if name is not None and node["name"] != name:
            continue
        if name_contains is not None and name_contains not in node["name"]:
            continue
        result.append(node)
    return result


def first(nodes, role_name=None, name=None, name_contains=None):
    matches = find(nodes, role_name, name, name_contains)
    return matches[0] if matches else None


def list_items(addr, bus, list_path):
    """返回 [(path, name)]，保持界面顺序。"""
    return [(path, prop(addr, bus, path, A11Y, "Name"))
            for _b, path in children(addr, bus, list_path)]

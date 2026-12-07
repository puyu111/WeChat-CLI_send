#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WeChat Linux 无障碍（AT-SPI）发送能力探测 —— 纯只读，不点击、不输入。

用途
----
判断 Linux 版微信是否把界面暴露成无障碍控件树，以及树里有没有
"可编辑输入框 + 会话列表"，从而决定能否像 Windows 的 UIA 方案那样发消息。

它只做读取：
  * 读 /proc 里微信进程的环境变量
  * 读 GNOME 的 toolkit-accessibility 开关
  * 通过 AT-SPI 总线遍历微信的控件树
  * 用 xdotool 列窗口（不按键）
  * 检查兜底工具是否存在

用法
----
    python3 tools/probe_wechat_a11y.py
    python3 tools/probe_wechat_a11y.py --max-nodes 3000 --out report.json

如果结论是 NOT_EXPOSED，先看脚本打印的微信进程环境：

  * 若 QT_ACCESSIBILITY 未设置，退出微信后用无障碍变量重启：
        QT_ACCESSIBILITY=1 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 /opt/wechat/wechat &
  * 若 QT_ACCESSIBILITY 已经是 1 却仍未注册，用 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1
    重启微信。WeChat 4.1.8 Linux 实测：加上这个变量后主进程会以 Qt 应用注册，
    控件树里能看到会话列表、输入框和发送按钮。
  * 从桌面图标启动的话，需要改 .desktop 的 Exec 或自启动项，否则重启不带变量。

然后重新运行本脚本。

结论与退出码
------------
CAPABLE     0  主进程已注册，且找到可编辑输入框 —— 有希望实现发送
PARTIAL     1  主进程已注册，但没找到可编辑输入框 —— 需要进一步看 dump
NOT_EXPOSED 2  主进程没有注册到无障碍总线 —— 当前无法用 AT-SPI 发送
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import deque
from datetime import datetime

A11Y = "org.a11y.atspi.Accessible"

# AT-SPI StateType 位定义（只用到几个）
STATE_EDITABLE = 1 << 7
STATE_FOCUSABLE = 1 << 11
STATE_SHOWING = 1 << 25
STATE_READ_ONLY = 1 << (42 - 32)  # 在第二个 uint32 里

TEXT_ROLES = {
    "text", "entry", "editable text", "document text",
    "paragraph", "text frame", "edit bar",
}
LIST_ROLES = {
    "list", "list box", "table", "tree", "tree table",
    "page tab list", "table row",
}
BUTTON_ROLES = {"push button", "button", "toggle button"}

SEND_WORDS = ("发送", "send", "提交", "submit")


# ---------------------------------------------------------------- 基础工具

def run(cmd, timeout=3.0):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None


def gdbus(addr, dest, path, method, *args, timeout=3.0):
    cmd = [
        "gdbus", "call", "--address", addr,
        "--dest", dest, "--object-path", path, "--method", method, *args,
    ]
    r = run(cmd, timeout=timeout)
    if r is None or r.returncode != 0:
        return ""
    return r.stdout.strip()


def parse_str(out):
    """从 gdbus 的 GVariant 文本里取出字符串。"""
    if not out:
        return ""
    m = re.search(r"<'(.*?)'>", out, re.S)
    if m:
        return m.group(1)
    m = re.search(r"^\('(.*)'\)$", out, re.S)
    if m:
        return m.group(1)
    m = re.search(r"'((?:[^'\\]|\\.)*)'", out, re.S)
    return m.group(1) if m else ""


def prop(addr, dest, path, iface, name, timeout=3.0):
    return parse_str(gdbus(
        addr, dest, path,
        "org.freedesktop.DBus.Properties.Get", iface, name,
        timeout=timeout,
    ))


def role_name(addr, dest, path, timeout=3.0):
    return parse_str(gdbus(
        addr, dest, path, A11Y + ".GetRoleName", timeout=timeout,
    ))


def children(addr, dest, path, timeout=3.0):
    out = gdbus(addr, dest, path, A11Y + ".GetChildren", timeout=timeout)
    return re.findall(r"\('(:[\d.]+)',\s*(?:objectpath\s*)?'([^']+)'\)", out)


def state_bits(addr, dest, path, timeout=3.0):
    out = gdbus(addr, dest, path, A11Y + ".GetState", timeout=timeout)
    vals = [int(x) for x in re.findall(r"uint32\s+(\d+)", out)]
    return vals[:2] if vals else []


# ---------------------------------------------------------------- 环境探测

def atspi_bus_address():
    r = run([
        "gdbus", "call", "--session",
        "--dest", "org.a11y.Bus", "--object-path", "/org/a11y/bus",
        "--method", "org.a11y.Bus.GetAddress",
    ])
    if r is None or r.returncode != 0:
        return None
    m = re.search(r"'(unix:[^']+)'", r.stdout)
    return m.group(1) if m else None


def gsettings_toolkit_a11y():
    r = run(["gsettings", "get", "org.gnome.desktop.interface", "toolkit-accessibility"])
    if r is None or r.returncode != 0:
        return None
    return r.stdout.strip()


def a11y_status_enabled():
    r = run([
        "gdbus", "call", "--session", "--dest", "org.a11y.Status",
        "--object-path", "/org/a11y/status",
        "--method", "org.freedesktop.DBus.Properties.Get",
        "org.a11y.Status", "IsEnabled",
    ])
    if r is None or r.returncode != 0:
        return None
    return "true" in r.stdout.lower()


def wechat_processes():
    """返回 [{pid, comm, cmdline, env{...}}]，按 pid 排序。"""
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as f:
                comm = f.read().strip()
        except OSError:
            continue
        if comm.lower() not in ("wechat", "weixin"):
            continue
        info = {"pid": pid, "comm": comm, "cmdline": "", "env": {}}
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                info["cmdline"] = f.read().replace(b"\0", b" ").decode(
                    "utf-8", errors="replace").strip()
        except OSError:
            pass
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                raw = f.read().split(b"\0")
            env = {}
            for item in raw:
                if b"=" in item:
                    k, v = item.split(b"=", 1)
                    env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
            info["env"] = {
                k: env.get(k, "")
                for k in (
                    "QT_ACCESSIBILITY",
                    "QT_LINUX_ACCESSIBILITY_ALWAYS_ON",
                    "QT_QPA_PLATFORM",
                    "XDG_SESSION_TYPE",
                    "WAYLAND_DISPLAY",
                    "DISPLAY",
                )
            }
        except OSError:
            info["env"] = {"error": "无法读取 environ（权限不足）"}
        found.append(info)
    return sorted(found, key=lambda x: x["pid"])


def fallback_tools():
    names = ["xdotool", "ydotool", "wtype", "wl-copy", "xclip", "xsel"]
    return {n: shutil.which(n) for n in names}


def xwayland_windows():
    """只列窗口，不激活、不按键。"""
    if not shutil.which("xdotool"):
        return []
    ids = set()
    for args in (["search", "--name", "微信"], ["search", "--class", "wechat"]):
        r = run(["xdotool"] + args)
        if r and r.returncode == 0:
            ids.update(x.strip() for x in r.stdout.splitlines() if x.strip().isdigit())
    wins = []
    for wid in sorted(ids):
        r = run(["xdotool", "getwindowname", wid])
        wins.append({"id": wid, "name": (r.stdout.strip() if r else "")})
    return wins


# ---------------------------------------------------------------- 应用枚举

def enumerate_apps(addr):
    """返回 [{bus, path, name, toolkit, version, top_children}]。"""
    out = gdbus(
        addr, "org.a11y.atspi.Registry",
        "/org/a11y/atspi/accessible/root", A11Y + ".GetChildren",
        timeout=5.0,
    )
    pairs = re.findall(r"\('(:[\d.]+)',\s*(?:objectpath\s*)?'([^']+)'\)", out)
    apps = []
    for bus, path in pairs:
        apps.append({
            "bus": bus,
            "path": path,
            "name": prop(addr, bus, path, A11Y, "Name", timeout=2.5),
            "toolkit": prop(addr, bus, path,
                            "org.a11y.atspi.Application", "ToolkitName", timeout=2.5),
            "version": prop(addr, bus, path,
                            "org.a11y.atspi.Application", "Version", timeout=2.5),
            "top_children": children(addr, bus, path, timeout=2.5),
        })
    return apps


def is_wechat_app(app):
    name = (app.get("name") or "").lower()
    if "wechatappex" in name:
        return False
    return ("wechat" in name) or ("weixin" in name) or ("微信" in name)


# ---------------------------------------------------------------- 控件树遍历

def walk_app(addr, app, max_nodes, max_depth, timeout, progress=True):
    """BFS 遍历一个应用的控件树，收集文本输入/列表/按钮。"""
    bus, path = app["bus"], app["path"]
    queue = deque([(path, 0)])
    seen = set()
    visited = 0
    outline = []
    text_inputs, lists, buttons, errors = [], [], [], []

    while queue and visited < max_nodes:
        node_path, depth = queue.popleft()
        if node_path in seen or depth > max_depth:
            continue
        seen.add(node_path)
        visited += 1

        r = role_name(addr, bus, node_path, timeout=timeout)
        n = prop(addr, bus, node_path, A11Y, "Name", timeout=timeout)
        if depth <= 6 and len(outline) < 400:
            outline.append({"depth": depth, "role": r, "name": n[:120], "path": node_path})

        if r in TEXT_ROLES:
            bits = state_bits(addr, bus, node_path, timeout=timeout)
            editable = bool(bits and bits[0] & STATE_EDITABLE)
            focusable = bool(bits and bits[0] & STATE_FOCUSABLE)
            showing = bool(bits and bits[0] & STATE_SHOWING)
            text_inputs.append({
                "role": r, "name": n[:160], "editable": editable,
                "focusable": focusable, "showing": showing, "path": node_path,
            })

        if r in BUTTON_ROLES and any(w in (n or "").lower() for w in SEND_WORDS):
            buttons.append({"role": r, "name": n[:160], "path": node_path})

        if r in LIST_ROLES:
            kids = children(addr, bus, node_path, timeout=timeout)
            names = []
            for kb, kp in kids[:40]:
                kn = prop(addr, kb, kp, A11Y, "Name", timeout=timeout)
                if kn:
                    names.append(kn[:60])
            if names:
                lists.append({
                    "role": r, "name": n[:120],
                    "child_count": len(kids), "sample": names[:8],
                    "path": node_path,
                })

        try:
            for kb, kp in children(addr, bus, node_path, timeout=timeout):
                if kp not in seen:
                    queue.append((kp, depth + 1))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{node_path}: {exc}")

        if progress and visited % 200 == 0:
            print(f"    ... 已访问 {visited} 个节点，队列 {len(queue)}", file=sys.stderr)

    return {
        "visited": visited,
        "truncated": bool(queue),
        "text_inputs": text_inputs,
        "lists": lists,
        "send_buttons": buttons,
        "outline": outline,
        "errors": errors,
    }


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser(description="探测 Linux 微信的无障碍发送能力（只读）")
    ap.add_argument("--max-nodes", type=int, default=1200, help="最多遍历节点数（默认 1200）")
    ap.add_argument("--max-depth", type=int, default=25, help="最大树深度（默认 25）")
    ap.add_argument("--timeout", type=float, default=2.5, help="单次 D-Bus 调用超时秒数")
    ap.add_argument("--out", default=None, help="JSON 报告路径")
    ap.add_argument("--all", action="store_true", help="同时遍历所有已注册应用（调试用）")
    args = ap.parse_args()

    report = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "env": {},
        "apps": [],
        "wechat": None,
        "conclusion": "NOT_EXPOSED",
    }

    print("=" * 64)
    print("WeChat Linux 无障碍（AT-SPI）发送能力探测 —— 只读")
    print("=" * 64)

    # 1. 基础环境
    env = {
        "session_type": os.environ.get("XDG_SESSION_TYPE", ""),
        "wayland_display": os.environ.get("WAYLAND_DISPLAY", ""),
        "display": os.environ.get("DISPLAY", ""),
        "gsettings_toolkit_accessibility": gsettings_toolkit_a11y(),
        "a11y_status_enabled": a11y_status_enabled(),
    }
    report["env"] = env
    print("\n[环境]")
    print(f"  会话类型: {env['session_type'] or '未知'}  "
          f"(WAYLAND_DISPLAY={env['wayland_display'] or '-'}, DISPLAY={env['display'] or '-'})")
    print(f"  gsettings toolkit-accessibility: {env['gsettings_toolkit_accessibility']}")
    print(f"  org.a11y.Status IsEnabled: {env['a11y_status_enabled']}")

    # 2. 微信进程
    procs = wechat_processes()
    print("\n[微信进程]")
    if not procs:
        print("  未发现 wechat/weixin 进程，请先启动微信。")
    for p in procs:
        print(f"  PID {p['pid']}  {p['comm']}  {p['cmdline'][:100]}")
        for k, v in p["env"].items():
            print(f"    {k}={v or '(未设置)'}")
    report["env"]["wechat_processes"] = procs

    # 3. AT-SPI 总线
    if not shutil.which("gdbus"):
        print("\n[!] 缺少 gdbus（glib2），无法查询无障碍总线。")
        return 2
    addr = atspi_bus_address()
    if not addr:
        print("\n[!] 无障碍总线不可用：org.a11y.Bus 没有返回地址。")
        print("    GNOME 下通常是 at-spi2-core 未运行；检查 systemctl --user status at-spi-dbus-bus")
        return 2
    print(f"\n[AT-SPI 总线] {addr}")
    report["env"]["atspi_bus"] = addr

    apps = enumerate_apps(addr)
    report["apps"] = [
        {k: a[k] for k in ("bus", "name", "toolkit", "version")}
        for a in apps
    ]
    print(f"\n[已注册应用] 共 {len(apps)} 个")
    for a in apps:
        mark = ""
        if is_wechat_app(a):
            mark = "  <-- 微信主进程候选"
        elif "wechatappex" in (a["name"] or "").lower():
            mark = "  (内嵌浏览器，不是主客户端)"
        print(f"  {a['bus']:<8} name={a['name']!r:<24} toolkit={a['toolkit']!r}{mark}")

    # 4. 定位微信主应用
    candidates = [a for a in apps if is_wechat_app(a)]
    if not candidates and args.all:
        candidates = [a for a in apps if a["top_children"]]

    if not candidates:
        print("\n[微信主进程] 未注册到无障碍总线  ✗")
        print("  → 控件树没有暴露，AT-SPI 方式无法定位输入框和会话列表。")
        qt_env = any(p["env"].get("QT_ACCESSIBILITY") == "1" for p in procs)
        if qt_env:
            print("  注意：微信进程已经带 QT_ACCESSIBILITY=1，却仍未注册。")
            print("  在 WeChat 4.1.8 Linux 上，用 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 重启")
            print("  后主进程会以 Qt 应用注册，控件树可用。先试这个：")
            print("      QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 /opt/wechat/wechat &")
            print("  若仍不出现，再考虑放弃 AT-SPI 发送方案。")
        else:
            print("  → 用无障碍环境变量重启微信后再测：")
            print("      QT_ACCESSIBILITY=1 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 /opt/wechat/wechat &")
        report["conclusion"] = "NOT_EXPOSED"
    else:
        app = candidates[0]
        is_wechat = is_wechat_app(app)
        label = "微信主进程" if is_wechat else "调试目标应用（--all）"
        print(f"\n[{label}] 已注册: {app['name']!r} toolkit={app['toolkit']!r}  ✓")
        print(f"  开始遍历控件树（最多 {args.max_nodes} 节点，深度 {args.max_depth}）...")
        result = walk_app(addr, app, args.max_nodes, args.max_depth, args.timeout)
        report["wechat"] = {"app": {k: app[k] for k in ("bus", "name", "toolkit", "version")},
                            "walk": result}

        print(f"\n[控件树] 访问 {result['visited']} 个节点"
              f"{'（达到上限，可能不完整）' if result['truncated'] else ''}")
        if result["text_inputs"]:
            print("  可编辑文本候选:")
            for t in result["text_inputs"]:
                flags = []
                if t["editable"]:
                    flags.append("editable")
                if t["focusable"]:
                    flags.append("focusable")
                if t["showing"]:
                    flags.append("showing")
                print(f"    role={t['role']!r} name={t['name']!r} [{', '.join(flags) or '-'}]")
        else:
            print("  可编辑文本候选: 无")
        if result["lists"]:
            print("  列表候选（可能是会话/消息列表）:")
            for item in result["lists"][:8]:
                print(f"    role={item['role']!r} children={item['child_count']} "
                      f"sample={item['sample']}")
        if result["send_buttons"]:
            print("  发送按钮候选:")
            for b in result["send_buttons"][:5]:
                print(f"    {b['name']!r} ({b['role']})")

        editable = [t for t in result["text_inputs"] if t["editable"]]
        if editable:
            report["conclusion"] = "CAPABLE"
            print("\n[结论] CAPABLE —— 找到可编辑输入框，发送有希望。")
        else:
            report["conclusion"] = "PARTIAL"
            print("\n[结论] PARTIAL —— 已注册，但没找到可编辑输入框。")
            print("  看 JSON 里的 outline / text_inputs，确认输入框是否以自定义控件出现。")

    # 5. 兜底能力（不做任何注入）
    tools = fallback_tools()
    wins = xwayland_windows()
    report["env"]["fallback_tools"] = tools
    report["env"]["xwayland_windows"] = wins
    print("\n[兜底工具]")
    print("  " + "  ".join(f"{k}={'有' if v else '无'}" for k, v in tools.items()))
    if wins:
        print(f"  XWayland 窗口: " + "；".join(f"{w['id']} {w['name']!r}" for w in wins))
    else:
        print("  未通过 xdotool 发现微信窗口（Wayland 原生窗口属正常现象）")
    print("  注意：坐标点击/按键注入是盲操作，脆弱且无法确认发送结果，不建议作为主方案。")

    # 6. 输出报告
    out = args.out or f"wechat-a11y-probe-{datetime.now():%Y%m%d-%H%M%S}.json"
    try:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f"\n报告已写入: {out}")
    except OSError as exc:
        print(f"\n[!] 写报告失败: {exc}")

    return {"CAPABLE": 0, "PARTIAL": 1, "NOT_EXPOSED": 2}.get(report["conclusion"], 2)


if __name__ == "__main__":
    sys.exit(main())

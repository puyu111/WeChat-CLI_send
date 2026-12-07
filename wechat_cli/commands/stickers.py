"""stickers 命令 — 列出和管理本地表情包库。"""

import json
import os
import shutil

import click

from ..core import stickers, wechat_stickers

_README = """# 本地表情包目录

把图片放在本目录，文件名格式：

    标签_任意名字.后缀

例如：

    开心_01.png
    无语_猫猫.gif
    害羞_比心.webp

- 标签 = 文件名第一个下划线前的部分，发送时按标签随机选一张
- 支持 png / jpg / jpeg / gif / webp / bmp
- 建库：wechat-cli stickers init（会尝试从微信本地缓存导入表情包）
- 加入图片：wechat-cli stickers add 标签 图片或目录
- 查看标签：wechat-cli stickers
- 发送：wechat-cli send "聊天名" --sticker 开心 --yes

可选 categories.json 把场景标签映射到多个细标签：

    {"傲娇": ["傲娇", "嫌弃", "拒绝", "生气"]}

目录也可以用环境变量 WECHAT_CLI_STICKERS 指定。
"""

_CATEGORIES = """{
  "傲娇": ["傲娇", "嫌弃", "拒绝", "生气"],
  "害羞": ["害羞", "卖萌", "比心"],
  "开心": ["开心", "得意", "赞"]
}
"""


def _err(msg, code=2):
    click.echo(f"[!] {msg}", err=True)
    raise SystemExit(code)


def _list(show_dir, fmt):
    info = stickers.summary()

    if show_dir:
        click.echo(info["dir"])
        return

    if fmt == "text":
        click.echo(f"目录: {info['dir']}")
        if not info["tags"]:
            click.echo(
                "（空）运行 wechat-cli stickers init 建库，再用 "
                "wechat-cli stickers add 标签 图片 加入图片"
            )
            return
        click.echo(f"共 {info['total']} 张，{len(info['tags'])} 个标签：")
        for tag, count in info["tags"].items():
            click.echo(f"  {tag}: {count}")
    else:
        click.echo(json.dumps(info, ensure_ascii=False, indent=2))


@click.group("stickers", invoke_without_command=True)
@click.option("--dir", "show_dir", is_flag=True, help="只显示表情包目录路径")
@click.option("--format", "fmt", default="json",
              type=click.Choice(["json", "text"]), help="输出格式")
@click.pass_context
def stickers_cmd(ctx, show_dir, fmt):
    """列出和管理本地表情包库

    \b
    图片放在 ~/.wechat-cli/stickers/，命名为 标签_任意名字.png。
    示例:
      wechat-cli stickers init                      # 建库：创建目录和说明
      wechat-cli stickers add 开心 ~/Pictures/a.png # 按标签加入图片
      wechat-cli stickers add 无语 ~/Pictures/pack/ # 整个目录加入
      wechat-cli stickers                           # 列出标签和数量
    """
    if ctx.invoked_subcommand is None:
        _list(show_dir, fmt)


def _import_wechat(folder, tag=None):
    click.echo("")
    click.echo("尝试从微信本地缓存导入表情包...")
    imported, skipped, notes = wechat_stickers.import_wechat_stickers(
        folder, tag=tag or wechat_stickers._DEFAULT_TAG
    )
    for note in notes:
        click.echo("  " + note)
    if imported:
        tail = f"，跳过 {skipped} 张" if skipped else ""
        click.echo(f"导入完成: {imported} 张{tail}")
    else:
        click.echo(f"未导入图片（跳过 {skipped} 张）")
    return imported


@stickers_cmd.command("init")
@click.option("--no-wechat", is_flag=True, help="不导入微信本地表情包")
def stickers_init(no_wechat):
    """建库：创建表情目录、说明文件，并尝试导入微信本地表情包"""
    folder = stickers.sticker_dir()
    os.makedirs(folder, exist_ok=True)
    created = []
    for name, content in (
        ("README.md", _README),
        ("categories.json", _CATEGORIES),
    ):
        path = os.path.join(folder, name)
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            created.append(name)
    click.echo(f"目录: {folder}")
    if created:
        click.echo("已创建: " + ", ".join(created))
    else:
        click.echo("目录已存在，未覆盖现有文件")
    if not no_wechat:
        _import_wechat(folder)
    click.echo("下一步: wechat-cli stickers add 标签 图片路径")


@stickers_cmd.command("import-wechat")
@click.option("--tag", "tag", default=None, help="导入后的标签（默认：微信表情）")
def stickers_import_wechat(tag):
    """从微信本地缓存导入自定义表情包

    \b
    需要先用 sudo wechat-cli init 提取数据库密钥。
    """
    folder = stickers.sticker_dir()
    os.makedirs(folder, exist_ok=True)
    _import_wechat(folder, tag)


@stickers_cmd.command("add")
@click.argument("tag")
@click.argument("paths", nargs=-1, required=True,
                type=click.Path(exists=True))
@click.option("--move", is_flag=True, help="移动文件而不是复制")
def stickers_add(tag, paths, move):
    """把图片加入表情库，文件名自动加「标签_」前缀

    \b
    示例:
      wechat-cli stickers add 开心 a.png b.gif
      wechat-cli stickers add 无语 ~/Pictures/pack/
    """
    tag = (tag or "").strip()
    if not tag:
        _err("标签不能为空")
    if "_" in tag:
        _err("标签不能包含下划线（下划线用于分隔标签和文件名）")

    folder = stickers.sticker_dir()
    os.makedirs(folder, exist_ok=True)

    sources = []
    for raw in paths:
        path = os.path.abspath(os.path.expanduser(raw))
        if os.path.isdir(path):
            for name in sorted(os.listdir(path)):
                item = os.path.join(path, name)
                if (
                    os.path.isfile(item)
                    and os.path.splitext(name)[1].lower()
                    in stickers.STICKER_EXTS
                ):
                    sources.append(item)
        elif os.path.splitext(path)[1].lower() in stickers.STICKER_EXTS:
            sources.append(path)
        else:
            click.echo(f"[!] 跳过不支持的图片格式: {path}", err=True)

    if not sources:
        _err("没有可加入的图片（支持 png/jpg/jpeg/gif/webp/bmp）")

    added = skipped = 0
    for src in sources:
        stem, ext = os.path.splitext(os.path.basename(src))
        if not stem.startswith(tag + "_"):
            stem = f"{tag}_{stem}"
        target = os.path.join(folder, stem + ext)
        if os.path.abspath(src) == target:
            skipped += 1
            continue
        n = 2
        while os.path.exists(target):
            target = os.path.join(folder, f"{stem}_{n}{ext}")
            n += 1
        if move:
            shutil.move(src, target)
        else:
            shutil.copy2(src, target)
        click.echo(target)
        added += 1

    tail = f"，跳过 {skipped} 张（已在库中）" if skipped else ""
    click.echo(f"加入 {added} 张{tail}")

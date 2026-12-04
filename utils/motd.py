"""共享 MOTD 解析与备注选择；不导入框架、不读取配置或运行数据。"""
import json
import re
import unicodedata
from typing import List, Optional, Tuple

MAX_REMARK_WIDTH = 50

# 备注取值来源：手填（默认）/ 服务端 MOTD
REMARK_SRC_MANUAL = "manual"
REMARK_SRC_MOTD = "motd"
REMARK_SOURCES = (REMARK_SRC_MANUAL, REMARK_SRC_MOTD)

# §色码：卡片字体不渲染它，留在备注里是一串乱码
MOTD_COLOR_CODE = re.compile(r"\u00a7[0-9a-zA-Z]")

# Minecraft \u4f20\u7edf 16 \u8272 \u2192 \u6d45\u8272\u5361\u7247/\u767d\u5e95\u4e0a\u7684\u5b89\u5168\u914d\u8272\u3002
# \u539f\u59cb\u6df1\u8272\u5728\u767d\u5e95\u672c\u6765\u5c31\u6e05\u6670\uff0c\u6d45\u8272\u7cfb\uff08\u767d/\u9ec4/\u9752/\u7070\u2026\uff09\u538b\u6df1\u5230\u80fd\u770b\u6e05\uff1b\u663e\u5f0f \u00a7f \u767d\u8272\u6298\u6210\u4e2d\u7070\u3002
MC_COLOR_SAFE = {
    "black": "#1f2328",
    "dark_blue": "#2c3fa8",
    "dark_green": "#2e7d32",
    "dark_aqua": "#1f7a7a",
    "dark_red": "#b03a3a",
    "dark_purple": "#7d2b8c",
    "gold": "#a97a0a",
    "gray": "#6b7280",
    "dark_gray": "#3f4754",
    "blue": "#4a5fd6",
    "green": "#3aa23f",
    "aqua": "#2b9e9e",
    "red": "#d64545",
    "light_purple": "#a05bc0",
    "yellow": "#b5980a",
    "white": "#4a4a4a",
}

# \u00a70-\u00a7f \u2192 \u989c\u8272\u540d\uff08\u5c0f\u5199\uff09\uff1b\u00a7r \u5355\u72ec\u5904\u7406\uff1b\u5176\u4f59 \u00a7x \u662f\u65e0\u8272\u683c\u5f0f\u7801\uff0c\u89c1 _append_legacy_runs\u3002
_MC_LEGACY_CODE = {
    "0": "black", "1": "dark_blue", "2": "dark_green", "3": "dark_aqua",
    "4": "dark_red", "5": "dark_purple", "6": "gold", "7": "gray",
    "8": "dark_gray", "9": "blue", "a": "green", "b": "aqua",
    "c": "red", "d": "light_purple", "e": "yellow", "f": "white",
}
# ASCII \u5b57\u6bcd\u6570\u5b57\uff08\u4e0e\u65e7 \u00a7[0-9a-zA-Z] \u540c\u53e3\u5f84\uff0c\u4e0d\u542b\u4e2d\u6587/emoji\uff09
_ASCII_ALNUM = "0123456789abcdefghijklmnopqrstuvwxyz"


def display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text)


def remark_src_of(entry: dict) -> str:
    """该服备注当前用哪个来源；认不了的写法一律回落到手填（默认值）"""
    src = str(entry.get("remark_src") or "").strip().lower()
    return src if src in REMARK_SOURCES else REMARK_SRC_MANUAL


def cached_remark_motd(entry: dict) -> str:
    return str(entry.get("remark_motd") or "").strip()


def effective_remark(entry: dict) -> str:
    """备注的最终显示值，全插件只有这一个口径。

    开关选了 MOTD 但还没采到过值时用空串会让卡片名字下面凭空缺一行，所以退回手填值
    （手填默认也是空，那就等于没有备注）——面板要靠 remark_motd 是否为空提示用户去同步。
    """
    if remark_src_of(entry) == REMARK_SRC_MOTD:
        cached = cached_remark_motd(entry)
        if cached:
            return cached
    return str(entry.get("remark") or "")


def _flatten_json_text(raw: str) -> Optional[str]:
    """MOTD 写成 JSON 文本组件时把所有 text/extra 拼成一行；解析不了返回 None。

    （纯文本口径仍保留；彩色结构由 motd_runs/_walk_json_runs 处理。）
    """
    try:
        node = json.loads(raw)
    except (ValueError, TypeError):
        return None
    parts: List[str] = []

    def walk(item):
        if isinstance(item, dict):
            for key in ("text", "extra", "contents", "content"):
                if key in item:
                    walk(item[key])
        elif isinstance(item, list):
            for sub in item:
                walk(sub)
        elif isinstance(item, str):
            parts.append(item)

    walk(node)
    return " ".join("".join(parts).split())


def _append_legacy_runs(text: str, ambient: Optional[str], runs: List[Tuple[str, Optional[str]]]) -> None:
    """把一段文本按 § 色码切成 (text, color_name|None) 段。

    ambient 是 JSON 父组件继承下来的颜色名（可为 None）；§r 回到 ambient。
    只认 §0-§f 颜色与 §r 重置，§l/o/n/m/k 等格式码与 §x(hex) 一律当无色跳过，
    clickEvent/hoverEvent 不在这里处理（由 JSON 遍历方直接不读）。
    """
    buf: List[str] = []
    color = ambient
    i, n = 0, len(text)

    def flush():
        if buf:
            runs.append(("".join(buf), color))
            buf.clear()

    while i < n:
        ch = text[i]
        if ch == "§" and i + 1 < n:
            code = text[i + 1].lower()
            if code in _MC_LEGACY_CODE:
                flush()
                color = _MC_LEGACY_CODE[code]
                i += 2
                continue
            if code == "r":
                flush()
                color = ambient
                i += 2
                continue
            if code in _ASCII_ALNUM:
                # 其它 ASCII 格式码（l/o/n/m/k…）：无色，跳两字符
                i += 2
                continue
            # § 后跟非 ASCII 字符（空格/中文/emoji/另一个 §）：§ 当普通字符
        buf.append(ch)
        i += 1
    flush()


def _walk_json_runs(node, ambient: Optional[str], runs: List[Tuple[str, Optional[str]]]) -> None:
    """递归 JSON 文本组件，按 color 字段继承分段着色；clickEvent/hoverEvent 一律忽略。"""
    if isinstance(node, dict):
        color = ambient
        c = node.get("color")
        if isinstance(c, str) and c in MC_COLOR_SAFE:
            color = c
        for key in ("text", "extra", "contents", "content"):
            if key in node:
                _walk_json_runs(node[key], color, runs)
    elif isinstance(node, list):
        for sub in node:
            _walk_json_runs(sub, ambient, runs)
    elif isinstance(node, str):
        _append_legacy_runs(node, ambient, runs)


def _coalesce(seq: List[Tuple[str, Optional[str]]]) -> List[Tuple[str, Optional[str]]]:
    """合并相邻同色段。"""
    out: List[Tuple[str, Optional[str]]] = []
    for text, color in seq:
        if out and out[-1][1] == color:
            out[-1] = (out[-1][0] + text, color)
        else:
            out.append((text, color))
    return out


def _truncate_chars(seq, max_width: int):
    """按显示宽度截断字符段，放不下以 … 收尾（与 truncate_by_width 同口径）。"""
    kept = []
    used = 0
    for ch, color in seq:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if used + w > max_width - 1:
            break
        kept.append((ch, color))
        used += w
    while kept and kept[-1][0].isspace():
        kept.pop()
    tail = kept[-1][1] if kept else None
    kept.append(("…", tail))
    return kept


def motd_runs(raw) -> Tuple[str, List[Tuple[str, Optional[str]]]]:
    """解析 MOTD 的颜色结构，返回 (plain, runs)。

    plain 与旧 clean_motd 完全一致（纯文本一行、按 MAX_REMARK_WIDTH 截断）；
    runs 是 [(text, 安全色hex|None), ...]，None 表示默认色，供 WebUI 与 /在线 图片分段着色。
    支持 §0-§f / §r 色码与 JSON 文本组件的 color 名称（16 传统色名）；hex 自定义色与
    clickEvent/hoverEvent 忽略。解析不出颜色时 runs 为 []，纯文本照样可用。
    """
    if raw is None:
        return "", []
    text = json.dumps(raw, ensure_ascii=False) if isinstance(raw, (dict, list)) else str(raw)
    text = text.strip()
    runs: List[Tuple[str, Optional[str]]] = []
    parsed_json = False
    if text.startswith("{") or text.startswith("["):
        try:
            node = json.loads(text)
            parsed_json = True
        except (ValueError, TypeError):
            node = None
        if node is not None:
            _walk_json_runs(node, None, runs)
    if not parsed_json:
        _append_legacy_runs(text, None, runs)

    # 字面量 \n → 空格，丢弃空段，合并相邻同色
    runs = [(t.replace("\\n", " "), c) for t, c in runs if t]
    runs = _coalesce(runs)
    # 字符级压缩空白（跨段统一成单个空格）
    seq: List[Tuple[str, Optional[str]]] = []
    prev_space = False
    for t, c in runs:
        for ch in t:
            if ch.isspace():
                if not prev_space:
                    seq.append((" ", c))
                    prev_space = True
            else:
                seq.append((ch, c))
                prev_space = False
    # 剥首尾空白
    while seq and seq[0][0] == " ":
        seq.pop(0)
    while seq and seq[-1][0] == " ":
        seq.pop()
    # 按宽度截断
    if display_width("".join(ch for ch, _ in seq)) > MAX_REMARK_WIDTH:
        seq = _truncate_chars(seq, MAX_REMARK_WIDTH)
    runs_hex = [(ch, MC_COLOR_SAFE.get(c)) for ch, c in seq]
    plain = "".join(ch for ch, _ in runs_hex)
    return plain, _coalesce(runs_hex)


def clean_motd(raw) -> str:
    """把服务端 MOTD 收成能进备注的一行（纯文本口径，与 motd_runs 的 plain 一致）。"""
    return motd_runs(raw)[0]


def status_motd(status):
    """保留 SLP 原始文本组件的颜色；旧版 mcstatus 回落到纯文本。"""
    raw = getattr(status, "raw", None)
    if isinstance(raw, dict) and raw.get("description") is not None:
        return motd_runs(raw["description"])
    value = getattr(status, "motd", None)
    to_plain = getattr(value, "to_plain", None)
    return motd_runs(to_plain() if callable(to_plain) else value)


def remark_runs_of(entry: dict):
    """MOTD 备注当前生效时的彩色分段；否则 None（前端按纯文本渲染 remark_display）。"""
    if remark_src_of(entry) == REMARK_SRC_MOTD and cached_remark_motd(entry):
        runs = entry.get("remark_motd_runs")
        if isinstance(runs, list) and runs:
            return runs
    return None



"""续作跟进交互式订阅核心模块（兼容 MoviePilot V2 / V3）。

提供：
1. 待处理续作项编号、元数据与忽略标记（忽略本次 vs 不再追踪）格式化/解析；
2. 质量、分辨率、洗版、过滤规则组、保存路径等预设与解析；
3. 微信 / 企业微信纯文本指令解析与多步配置向导状态机；
4. Telegram / Slack 内联按钮构建与兼容渲染。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

# 与 MoviePilot-Frontend constants.ts 保持一致的正则值
QUALITY_OPTIONS: List[Tuple[str, str]] = [
    ("默认", ""),
    ("蓝光原盘", "Blu-?Ray.+VC-?1|Blu-?Ray.+AVC|UHD.+blu-?ray.+HEVC|MiniBD"),
    ("Remux", "Remux"),
    ("Blu-Ray", "Blu-?Ray"),
    ("UHD", "UHD|UltraHD"),
    ("WEB-DL", "WEB-?DL|WEB-?RIP"),
    ("HDTV", "HDTV"),
    ("H.265 / HEVC", "[Hx].?265|HEVC"),
    ("H.264 / AVC", "[Hx].?264|AVC"),
]

RESOLUTION_OPTIONS: List[Tuple[str, str]] = [
    ("默认", ""),
    ("4K (2160p)", "4K|2160p|x2160"),
    ("1080p", "1080[pi]|x1080"),
    ("720p", "720[pi]|x720"),
]

# 常用质量/分辨率一键组合预设: (展示名, resolution_regex, quality_regex)
QUALITY_COMBO_PRESETS: List[Tuple[str, str, str]] = [
    ("恢复默认", "", ""),
    ("4K (2160p)", "4K|2160p|x2160", ""),
    ("1080p", "1080[pi]|x1080", ""),
    ("4K + WEB-DL", "4K|2160p|x2160", "WEB-?DL|WEB-?RIP"),
    ("4K + 蓝光原盘", "4K|2160p|x2160", "Blu-?Ray.+VC-?1|Blu-?Ray.+AVC|UHD.+blu-?ray.+HEVC|MiniBD"),
    ("4K + Remux", "4K|2160p|x2160", "Remux"),
    ("1080p + WEB-DL", "1080[pi]|x1080", "WEB-?DL|WEB-?RIP"),
    ("1080p + Blu-Ray", "1080[pi]|x1080", "Blu-?Ray"),
    ("蓝光原盘 (不限分辨率)", "", "Blu-?Ray.+VC-?1|Blu-?Ray.+AVC|UHD.+blu-?ray.+HEVC|MiniBD"),
    ("WEB-DL (不限分辨率)", "", "WEB-?DL|WEB-?RIP"),
    ("Remux (不限分辨率)", "", "Remux"),
]

_QUALITY_LABEL_BY_VALUE: Dict[str, str] = {v: k for k, v in QUALITY_OPTIONS if v}
_RESOLUTION_LABEL_BY_VALUE: Dict[str, str] = {v: k for k, v in RESOLUTION_OPTIONS if v}

# 常用简称映射（支持用户手输如 "4k webdl" / "分辨率=4k 质量=remux"）
_RESOLUTION_ALIASES: Dict[str, str] = {
    "4k": "4K|2160p|x2160",
    "2160": "4K|2160p|x2160",
    "2160p": "4K|2160p|x2160",
    "uhd": "4K|2160p|x2160",
    "1080": "1080[pi]|x1080",
    "1080p": "1080[pi]|x1080",
    "fhd": "1080[pi]|x1080",
    "720": "720[pi]|x720",
    "720p": "720[pi]|x720",
    "hd": "720[pi]|x720",
}

_QUALITY_ALIASES: Dict[str, str] = {
    "原盘": "Blu-?Ray.+VC-?1|Blu-?Ray.+AVC|UHD.+blu-?ray.+HEVC|MiniBD",
    "蓝光原盘": "Blu-?Ray.+VC-?1|Blu-?Ray.+AVC|UHD.+blu-?ray.+HEVC|MiniBD",
    "remux": "Remux",
    "bluray": "Blu-?Ray",
    "blu-ray": "Blu-?Ray",
    "蓝光": "Blu-?Ray",
    "webdl": "WEB-?DL|WEB-?RIP",
    "web-dl": "WEB-?DL|WEB-?RIP",
    "web": "WEB-?DL|WEB-?RIP",
    "hdtv": "HDTV",
    "h265": "[Hx].?265|HEVC",
    "h.265": "[Hx].?265|HEVC",
    "hevc": "[Hx].?265|HEVC",
    "h264": "[Hx].?264|AVC",
    "h.264": "[Hx].?264|AVC",
    "avc": "[Hx].?264|AVC",
}

CANCEL_WORDS = {"取消", "退出", "关闭", "q", "quit", "exit", "cancel"}
BACK_WORDS = {"返回", "上一步", "back", "b"}
CONFIRM_WORDS = {"0", "确认", "确定", "提交", "订阅", "ok", "yes", "y"}

PAGE_SIZE = 8


@dataclass
class InteractiveSession:
    """单个用户的微信/企业微信多步交互会话。"""

    user_id: str
    channel: Any = None
    source: Optional[str] = None
    username: Optional[str] = None
    chat_id: Optional[str] = None
    mode: str = "list"
    page: int = 0
    target_key: Optional[str] = None
    target_seq: Optional[int] = None
    draft: Dict[str, Any] = field(default_factory=dict)
    season_options: List[Dict[str, Any]] = field(default_factory=list)
    rule_group_options: List[str] = field(default_factory=list)
    save_path_options: List[Dict[str, str]] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)

    def touch(self) -> None:
        self.updated_at = time.time()

    def is_expired(self, timeout_seconds: int) -> bool:
        return (time.time() - self.updated_at) > max(30, timeout_seconds)


def build_tv_marker(
    season_number: Optional[int],
    episode_number: Optional[int],
    air_date: Optional[str],
) -> str:
    """构造单次剧集提醒指纹，用于“忽略本次但继续追踪后续新集/新季”。"""
    s = int(season_number or 0)
    e = int(episode_number or 0)
    d = (air_date or "")[:10]
    return f"tv:S{s:02d}E{e:02d}:{d}"


def build_movie_marker(tmdbid: Any, air_date: Optional[str]) -> str:
    """构造单次电影提醒指纹，用于“忽略本次但继续追踪系列下一部”。"""
    d = (air_date or "")[:10]
    return f"movie:{tmdbid}:{d}"


def format_quality_summary(quality: Optional[str], resolution: Optional[str]) -> str:
    """格式化当前质量/分辨率摘要。"""
    parts: List[str] = []
    if resolution:
        parts.append(_RESOLUTION_LABEL_BY_VALUE.get(resolution, resolution))
    if quality:
        parts.append(_QUALITY_LABEL_BY_VALUE.get(quality, quality))
    return " + ".join(parts) if parts else "默认"


def format_best_version_summary(
    best_version: Optional[int],
    best_version_full: Optional[int],
    is_tv: bool,
) -> str:
    """格式化洗版模式摘要。"""
    if best_version is None:
        return "默认"
    if not best_version:
        return "关闭"
    if is_tv and best_version_full:
        return "开启（全集洗版）"
    if is_tv:
        return "开启（分集洗版）"
    return "开启"


def parse_custom_quality_input(text: str) -> Tuple[Optional[str], Optional[str], bool]:
    """解析用户自定义输入的质量/分辨率文本。

    支持：
    - 预设编号 "0" ~ "10"
    - 关键词组合，如 "4k web-dl"、"1080p 蓝光原盘"
    - 键值形式，如 "分辨率=4k 质量=Remux"

    返回: (resolution_value_or_None, quality_value_or_None, matched)
    注：返回 "" 表示显式重置为默认；None 表示该项未提及保持原值。
    """
    raw = (text or "").strip()
    if not raw:
        return None, None, False

    if raw.isdigit():
        idx = int(raw)
        if 0 <= idx < len(QUALITY_COMBO_PRESETS):
            _, res_val, qual_val = QUALITY_COMBO_PRESETS[idx]
            return res_val, qual_val, True
        return None, None, False

    if raw in {"默认", "恢复默认", "清除", "不限"}:
        return "", "", True

    resolution: Optional[str] = None
    quality: Optional[str] = None
    matched = False

    # 先解析 key=value 形式
    kv_pattern = re.compile(
        r"(分辨率|resolution|res|质量|quality|qual)\s*[=:：]\s*([^\s,，;；]+)",
        re.IGNORECASE,
    )
    for key, val in kv_pattern.findall(raw):
        k_lower = key.lower()
        v_lower = val.lower()
        if k_lower in {"分辨率", "resolution", "res"}:
            if v_lower in {"默认", "无", "不限", "none", "default"}:
                resolution = ""
            else:
                resolution = _RESOLUTION_ALIASES.get(v_lower, val)
            matched = True
        else:
            if v_lower in {"默认", "无", "不限", "none", "default"}:
                quality = ""
            else:
                quality = _QUALITY_ALIASES.get(v_lower, val)
            matched = True

    if matched:
        return resolution, quality, True

    # 再按空格/+/逗号分词匹配别名
    tokens = [t.strip() for t in re.split(r"[\s+,，/]+", raw) if t.strip()]
    for token in tokens:
        t_lower = token.lower()
        if t_lower in _RESOLUTION_ALIASES:
            resolution = _RESOLUTION_ALIASES[t_lower]
            matched = True
        elif t_lower in _QUALITY_ALIASES:
            quality = _QUALITY_ALIASES[t_lower]
            matched = True

    return resolution, quality, matched


def parse_followup_command(arg_str: str) -> Tuple[str, Optional[int]]:
    """解析 /fu 或 `续作` 后的参数文本。

    返回 (action, seq):
    - ("list", None)       查看待处理列表
    - ("help", None)       查看指令帮助
    - ("scan", None)       立即执行一次续作检查
    - ("add", seq)         一键默认订阅
    - ("cfg", seq)         进入配置向导
    - ("skip", seq)        忽略本次提醒（保留追踪）
    - ("mute", seq)        不再追踪该系列（永久屏蔽）
    - ("invalid", None)    无法识别
    """
    raw = (arg_str or "").strip()
    if not raw:
        return "list", None

    lowered = raw.lower()
    if lowered in {"list", "ls", "列表", "待处理", "查看"}:
        return "list", None
    if lowered in {"help", "h", "?", "？", "帮助"}:
        return "help", None
    if lowered in {"scan", "check", "run", "检查", "扫描", "刷新"}:
        return "scan", None

    # 纯编号 "#1" 或 "1" -> 一键默认订阅
    m_num = re.fullmatch(r"#?(\d+)", raw)
    if m_num:
        return "add", int(m_num.group(1))

    # 紧凑或带空格的动作+编号，例如: "选 1", "选1", "cfg 1", "c1", "略 1", "停 1", "忽略 1", "不再追踪 1"
    m_act = re.fullmatch(
        r"(订阅|追加|add|a|选|配置|自选|设置|cfg|config|c|略|忽略|跳过|忽略本次|skip|s|停|停止|停止追踪|不再追踪|不再提醒|屏蔽|mute|ignore|m)\s*#?(\d+)",
        raw,
        re.IGNORECASE,
    )
    if m_act:
        verb = m_act.group(1).lower()
        seq = int(m_act.group(2))
        if verb in {"订阅", "追加", "add", "a"}:
            return "add", seq
        if verb in {"选", "配置", "自选", "设置", "cfg", "config", "c"}:
            return "cfg", seq
        if verb in {"略", "忽略", "跳过", "忽略本次", "skip", "s"}:
            return "skip", seq
        if verb in {"停", "停止", "停止追踪", "不再追踪", "不再提醒", "屏蔽", "mute", "ignore", "m"}:
            return "mute", seq

    return "invalid", None


def parse_plain_text_trigger(text: str) -> Tuple[bool, str]:
    """判断微信普通文本是否以中文快捷触发词（`续作` / `跟进`）开头。

    例如:
    - "续作" -> (True, "")
    - "续作 1" -> (True, "1")
    - "续作 选 1" -> (True, "选 1")
    - "续作略1" -> (True, "略1")
    """
    raw = (text or "").strip()
    if not raw:
        return False, ""
    if raw in {"续作", "续作列表", "续作跟进"}:
        return True, ""
    m = re.match(r"^(?:续作跟进|续作)(?:\s+|(?=[#0-9选配略忽跳停屏订阅帮检扫]))(.*)$", raw)
    if m:
        return True, m.group(1).strip()
    return False, ""


def build_notification_hint(seq: int) -> str:
    """附加在续作通知末尾的微信/企业微信快捷回复指引。"""
    return (
        f"📌 编号 #{seq}\n\n"
        f"回复 /fu {seq} 一键订阅 · /fu 选 {seq} 配参数\n"
        f"回复 /fu 略 {seq} 忽略本次 · /fu 停 {seq} 不再追踪\n"
        f"回复 /fu 查看列表（进入纯数字交互）"
    )


def build_inline_buttons(plugin_id: str, key: str) -> List[List[Dict[str, str]]]:
    """构造 Telegram/Slack 四项内联按钮。"""
    return [
        [
            {"text": "📼 一键订阅", "callback_data": f"[PLUGIN]{plugin_id}|add|{key}"},
            {"text": "⚙️ 自选配置", "callback_data": f"[PLUGIN]{plugin_id}|cfg|{key}"},
        ],
        [
            {"text": "⏭️ 忽略本次", "callback_data": f"[PLUGIN]{plugin_id}|skip|{key}"},
            {"text": "🚫 不再追踪", "callback_data": f"[PLUGIN]{plugin_id}|mute|{key}"},
        ],
    ]


def render_help_text() -> str:
    """渲染指令帮助文本。"""
    return (
        "📖 续作跟进 · 快捷指令\n\n"
        "/fu · 查看待处理列表（开启纯数字模式）\n"
        "/fu 1 · 一键默认订阅\n"
        "/fu 选 1 · 自选季数/质量/洗版/路径\n"
        "/fu 略 1 · 忽略本次（保留后续追踪）\n"
        "/fu 停 1 · 不再追踪该系列\n"
        "/fu 检查 · 立即扫描续作更新\n\n"
        "💡 未开全局 AI 时也可直接发「续作」「续作 1」「续作 选 1」"
    )


def render_pending_list(
    items: Sequence[Tuple[int, str, Dict[str, Any]]],
    page: int = 0,
    page_size: int = PAGE_SIZE,
    session_active: bool = True,
) -> Tuple[str, str, int, int]:
    """渲染待处理续作列表，返回 (title, text, actual_page, total_pages)。"""
    total = len(items)
    if total == 0:
        return (
            "📋 待确认续作为空",
            "当前没有待确认的续作提醒。\n\n发送 /fu 检查 可立即扫描一次续作更新。",
            0,
            1,
        )

    total_pages = max(1, (total + page_size - 1) // page_size)
    actual_page = min(max(0, page), total_pages - 1)
    start = actual_page * page_size
    page_slice = items[start : start + page_size]

    lines: List[str] = []
    for seq, key, data in page_slice:
        meta = data.get("_meta") or {}
        mtype = data.get("mtype") or (key.split(".", 1)[0] if "." in key else "")
        icon = "📺" if mtype == "电视剧" else "🎬"
        title_year = f"{data.get('title', '未知')} ({data.get('year', '')})".replace(" ()", "")
        detail_parts: List[str] = []
        if mtype == "电视剧" and meta.get("season_number"):
            ep = meta.get("episode_number")
            if ep:
                detail_parts.append(f"S{int(meta['season_number']):02d}E{int(ep):02d}")
            else:
                detail_parts.append(f"第{int(meta['season_number'])}季")
        elif meta.get("collection_name"):
            detail_parts.append(str(meta["collection_name"]))
        if meta.get("air_date"):
            detail_parts.append(str(meta["air_date"])[:10])
        detail_str = f" · {' · '.join(detail_parts)}" if detail_parts else ""
        lines.append(f"[{seq}] {icon} {title_year}{detail_str}")

    lines.append("")
    if session_active:
        footer = "直接回复：1 订阅 · 选1 配参数 · 略1 忽略 · 停1 屏蔽"
        if total_pages > 1:
            footer += "\n翻页：上一页 / 下一页 · 退出 结束交互"
        else:
            footer += " · 退出"
        lines.append(footer)
    else:
        lines.append("回复：/fu 1 订阅 · /fu 选 1 · /fu 略 1 · /fu 停 1")

    title = f"📋 待确认续作（{total} 项" + (
        f" · {actual_page + 1}/{total_pages} 页）" if total_pages > 1 else "）"
    )
    return title, "\n".join(lines), actual_page, total_pages


def render_config_menu(
    seq: int,
    data: Dict[str, Any],
    draft: Dict[str, Any],
    season_options: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, str]:
    """渲染订阅前自选配置总览菜单。"""
    mtype = data.get("mtype") or "电视剧"
    is_tv = mtype == "电视剧"
    title_year = f"{data.get('title', '未知')} ({data.get('year', '')})".replace(" ()", "")

    quality_str = format_quality_summary(draft.get("quality"), draft.get("resolution"))
    best_ver_str = format_best_version_summary(
        draft.get("best_version"),
        draft.get("best_version_full"),
        is_tv=is_tv,
    )
    fg = draft.get("filter_groups")
    fg_str = "、".join(fg) if fg else "默认"
    save_path_str = draft.get("save_path") or "默认"

    lines: List[str] = []
    if is_tv:
        season = draft.get("season")
        season_hint = ""
        if season_options:
            nums = [int(s["season"]) for s in season_options if s.get("season") is not None]
            if nums:
                season_hint = f"（可选: {','.join(str(n) for n in nums)}）"
        start_ep = int(draft.get("start_episode") or 0)
        start_ep_str = f"第 {start_ep} 集起" if start_ep > 0 else "整季"
        lines.extend(
            [
                f"[1] 季数：第 {season or 1} 季{season_hint}",
                f"[2] 起始集：{start_ep_str}",
                f"[3] 质量：{quality_str}",
                f"[4] 洗版：{best_ver_str}",
                f"[5] 规则组：{fg_str}",
                f"[6] 路径：{save_path_str}",
            ]
        )
        max_idx = 6
    else:
        lines.extend(
            [
                f"[1] 质量：{quality_str}",
                f"[2] 洗版：{best_ver_str}",
                f"[3] 规则组：{fg_str}",
                f"[4] 路径：{save_path_str}",
            ]
        )
        max_idx = 4

    lines.extend(
        [
            "",
            f"回复 1~{max_idx} 修改 · 0 或 确认 提交订阅",
            "略 忽略本次 · 停 不再追踪 · 返回 · 取消",
        ]
    )
    return f"⚙️ 订阅配置 · {title_year} [#{seq}]", "\n".join(lines)


def render_season_prompt(season_options: List[Dict[str, Any]], current_season: Optional[int]) -> Tuple[str, str]:
    """渲染选择季数提示。"""
    lines = [f"当前：第 {current_season or 1} 季"]
    if season_options:
        lines.append("")
        for s in season_options:
            num = s.get("season")
            ep_cnt = s.get("episode_count")
            name = s.get("name") or f"第 {num} 季"
            cnt_txt = f"（{ep_cnt} 集）" if ep_cnt else ""
            lines.append(f"[{num}] {name}{cnt_txt}")
    lines.extend(["", "回复季号数字（如 2），或回复「返回」"])
    return "📺 选择订阅季数", "\n".join(lines)


def render_start_episode_prompt(current_start: int, suggested_start: int) -> Tuple[str, str]:
    """渲染修改起始集数提示。"""
    cur_str = f"第 {current_start} 集起" if current_start > 0 else "整季 (0)"
    sug_str = f"建议：第 {suggested_start} 集" if suggested_start > 0 else "建议：0（整季）"
    lines = [
        f"当前：{cur_str} · {sug_str}",
        "",
        "回复起始集数（0 表示整季），或回复「返回」",
    ]
    return "🔢 设置起始集数", "\n".join(lines)


def render_quality_prompt(current_quality: Optional[str], current_resolution: Optional[str]) -> Tuple[str, str]:
    """渲染质量/分辨率选择提示。"""
    lines = [f"当前：{format_quality_summary(current_quality, current_resolution)}", ""]
    for idx, (label, _, _) in enumerate(QUALITY_COMBO_PRESETS):
        lines.append(f"[{idx}] {label}")
    lines.extend(["", "回复 0~10，或直接输入关键词（如 4k web-dl），「返回」取消"])
    return "🎞️ 选择质量与分辨率", "\n".join(lines)


def render_best_version_prompt(is_tv: bool, best_version: Optional[int], best_version_full: Optional[int]) -> Tuple[str, str]:
    """渲染洗版模式选择提示。"""
    cur = format_best_version_summary(best_version, best_version_full, is_tv=is_tv)
    lines = [
        f"当前：{cur}",
        "",
        "[0] 恢复默认",
        "[1] 关闭洗版",
    ]
    if is_tv:
        lines.append("[2] 开启洗版（分集）")
        lines.append("[3] 开启洗版（全集）")
        hint = "回复 0~3，或回复「返回」"
    else:
        lines.append("[2] 开启洗版")
        hint = "回复 0~2，或回复「返回」"
    lines.extend(["", hint])
    return "♻️ 选择洗版模式", "\n".join(lines)


def render_filter_groups_prompt(
    rule_groups: List[str],
    current_groups: Optional[List[str]],
) -> Tuple[str, str]:
    """渲染过滤规则组选择提示。"""
    cur = "、".join(current_groups) if current_groups else "默认"
    lines = [f"当前：{cur}", "", "[0] 恢复默认"]
    if rule_groups:
        for idx, name in enumerate(rule_groups, start=1):
            lines.append(f"[{idx}] {name}")
        lines.extend(["", "回复编号（多选用逗号分隔，如 1,2），或「返回」"])
    else:
        lines.extend(["（未读取到自定义规则组）", "", "回复 0 恢复默认，或直接输入名称，「返回」取消"])
    return "🛡️ 选择过滤规则组", "\n".join(lines)


def render_save_path_prompt(
    save_path_options: List[Dict[str, str]],
    current_path: Optional[str],
) -> Tuple[str, str]:
    """渲染下载保存路径选择提示。"""
    lines = [f"当前：{current_path or '默认'}", "", "[0] 恢复默认"]
    for idx, opt in enumerate(save_path_options, start=1):
        label = opt.get("label") or opt.get("path") or ""
        path = opt.get("path") or ""
        if label and label != path:
            lines.append(f"[{idx}] {label}（{path}）")
        else:
            lines.append(f"[{idx}] {path}")
    lines.extend(["", "回复编号或直接输入路径（如 /downloads/tv），「返回」取消"])
    return "📁 选择保存路径", "\n".join(lines)


def format_subscribe_receipt(
    data: Dict[str, Any],
    applied: Dict[str, Any],
) -> Tuple[str, str]:
    """渲染订阅成功回执。"""
    mtype = data.get("mtype") or "电视剧"
    is_tv = mtype == "电视剧"
    title_year = f"{data.get('title', '未知')} ({data.get('year', '')})".replace(" ()", "")
    lines: List[str] = []
    if is_tv:
        season = applied.get("season") or data.get("season") or 1
        start_ep = int(applied.get("start_episode") or 0)
        ep_desc = f"第 {start_ep} 集起" if start_ep > 0 else "整季"
        lines.append(f"📺 季数：第 {season} 季（{ep_desc}）")
    else:
        lines.append("🎬 类型：电影")

    custom_parts: List[str] = []
    if applied.get("resolution") or applied.get("quality"):
        custom_parts.append(
            f"质量/分辨率：{format_quality_summary(applied.get('quality'), applied.get('resolution'))}"
        )
    if applied.get("best_version") is not None:
        custom_parts.append(
            f"洗版：{format_best_version_summary(applied.get('best_version'), applied.get('best_version_full'), is_tv)}"
        )
    if applied.get("filter_groups"):
        custom_parts.append(f"规则组：{'、'.join(applied['filter_groups'])}")
    if applied.get("save_path"):
        custom_parts.append(f"保存路径：{applied['save_path']}")

    if custom_parts:
        lines.extend(f"⚙️ {p}" for p in custom_parts)
    else:
        lines.append("📋 配置：默认订阅配置")

    return f"✅ 订阅成功：{title_year}", "\n".join(lines)

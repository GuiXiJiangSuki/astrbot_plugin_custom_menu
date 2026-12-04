"""QQ 官方机器人按钮菜单 — 为 custom_menu 插件提供可点击菜单

照 astrbot_plugin_qq_group_manage 的按钮实现：
  · 用 send_group_markdown(group_id, markdown, keyboard=...) 发带按钮的卡片
  · 按钮 action.type=1（回调），data 形如 "cm:menu:<菜单id>"
  · 用户点击 → QQ 发 BotInteraction 事件 → 解析 button_data → 触发对应菜单

按钮布局（每行 2 个，最多 5 行 = 10 个按钮）：
  第1行  今天是什么小猪 | 群分析总结
  第2行  视频解析      | CSGO开箱
  第3行  HLTV-CS 查询  | 音乐点歌
  第4行  三角洲查询    | 表情包制作
  第5行  B站功能菜单   | 查询系统状态

「查询系统状态」是特殊按钮，点击触发 /状态 指令（不是菜单）。
"""
from __future__ import annotations

import hashlib
import re

import aiohttp
from typing import Any

PLUGIN_NAME = "astrbot_plugin_custom_menu"

# 按钮回调数据前缀
CALLBACK_PREFIX = "cm"

# 按钮 data 格式：cm:menu:<菜单id>  或  cm:cmd:<指令>
CALLBACK_RE = re.compile(r"^cm:(menu|cmd):(.+)$")

# 特殊按钮：直接触发指令（不是打开菜单）
SPECIAL_COMMANDS = {
    "查询系统状态": "状态",
}

# 菜单卡片的标题与副标题
MENU_TITLE = "汐糖喵の功能菜单"
MENU_SUBTITLE = "请点击下方按钮使用汐糖喵~"

# 按钮样式
STYLE_DEFAULT = 1      # 蓝色主按钮
STYLE_GREY = 0         # 灰色次级按钮

# QQ 键盘行数上限
MAX_ROWS = 5
# 每行按钮数
BUTTONS_PER_ROW = 2


def _safe_id(label: str) -> str:
    """生成按钮 id：只保留字母数字下划线连字符。"""
    safe = re.sub(r"[^0-9A-Za-z_-]+", "-", label).strip("-")
    if not safe:
        safe = hashlib.sha1(label.encode("utf-8")).hexdigest()[:8]
    return safe


def _button(
    label: str,
    send_text: str,
    *,
    style: int = STYLE_DEFAULT,
) -> dict[str, Any]:
    """构造一个 QQ「指令按钮」。

    QQ 官方按钮 action.type 有两种：
        1 = 回调按钮 → 点击后服务端收到 BotInteraction 事件，需要插件处理
        2 = 指令按钮 → 点击后【客户端自动把 data 当作消息发出去】

    用户要求「点按钮就自动发出对应文字」，所以用 type=2。
    好处：完全不需要服务端处理回调，用户点击后群里会直接出现
    一条他自己发的文字消息，然后插件按普通触发词流程响应。

    Args:
        label: 按钮显示文字
        send_text: 点击后客户端自动发送的文字

    Returns:
        QQ keyboard 按钮结构
    """
    return {
        "id": f"cm-{_safe_id(label)}-{hashlib.sha1(send_text.encode()).hexdigest()[:8]}",
        "render_data": {
            "label": label,
            "visited_label": label,
            "style": style,
        },
        "action": {
            "type": 2,                     # 2 = 指令按钮：客户端自动发送 data
            "data": send_text,
            "permission": {"type": 2},     # 2 = 所有人可用
            "unsupport_tips": "请更新 QQ 客户端后点击按钮",
        },
    }


def build_keyboard_from_items(items: list[dict]) -> dict[str, Any]:
    """从「功能项列表」构造按钮键盘。

    这是新的核心逻辑（照用户需求）：
        · 每个按钮 = 一个功能项
        · 按钮文字 = 功能项的「功能名称」（如「表情包制作」）
        · 点击后 QQ 自动发送 = 功能项的「功能指令」（如 /表情列表）

    QQ 键盘限制：最多 5 行，每行最多 3 个按钮。

    Args:
        items: 功能项列表，每项含 name / command / desc

    Returns:
        QQ keyboard 结构
    """
    import logging

    logger = logging.getLogger(PLUGIN_NAME)

    buttons: list[dict[str, Any]] = []
    for it in items:
        name = str(it.get("name") or "").strip()
        if not name:
            continue

        # 指令优先级：
        #   ① 后台「功能指令」字段（用户显式配置，最准）
        #   ② 从 desc 里自动提取（兼容老数据，desc 常写「指令：/xxx」）
        #   ③ 用功能名称兜底（有些功能没有独立指令，
        #      比如「视频解析」是发链接自动识别，
        #      这类功能点按钮发它自己的名字，至少不会「点了没反应」）
        cmd = str(it.get("command") or "").strip()
        source = "配置"
        if not cmd:
            cmd = _extract_command_from_desc(str(it.get("desc") or ""))
            source = "desc提取"
        if not cmd:
            cmd = name
            source = "名称兜底"

        logger.debug("[ButtonMenu] 按钮 %s → %s（%s）", name, cmd, source)
        buttons.append(_button(name, cmd))

    # 两两一行（QQ 手机上 2 列最好按）
    rows: list[dict[str, Any]] = []
    for i in range(0, len(buttons), BUTTONS_PER_ROW):
        rows.append({"buttons": buttons[i:i + BUTTONS_PER_ROW]})
        if len(rows) >= MAX_ROWS:
            break

    return {"content": {"rows": rows}}


def _extract_command_from_desc(desc: str) -> str:
    """从功能描述里提取指令（兼容没填 command 的老数据）。

    常见格式：
        "查询可以制作的表情包\n指令：/表情列表"
        "查看今日比赛 /match"
        "查询三角洲出货 帮助 /df"

    Returns:
        提取到的指令（带 / 前缀），提取不到返回 ""
    """
    import re as _re

    if not desc:
        return ""

    # 1. 优先匹配「指令：/xxx」
    m = _re.search(r"指令[：:]\s*(/[^\s，,。\n]+)", desc)
    if m:
        return m.group(1)

    # 2. 匹配任意 /xxx（取第一个）
    m = _re.search(r"(/[A-Za-z0-9_\u4e00-\u9fff]{1,20})", desc)
    if m:
        return m.group(1)

    return ""


def collect_items_from_menu(menu: dict) -> list[dict]:
    """从一个菜单里收集所有功能项（跨分组）。"""
    out: list[dict] = []
    for g in (menu.get("groups") or []):
        for it in (g.get("items") or []):
            if isinstance(it, dict):
                out.append(it)
    return out


def build_menu_keyboard(menus: list[dict]) -> dict[str, Any]:
    """根据菜单列表构造键盘（兼容旧接口）。

    现在改为：把「菜单」总菜单里的所有功能项拿来当按钮。
    如果找不到总菜单，就退化为用各菜单名当按钮。
    """
    # 优先找名字叫「菜单」的总菜单
    main_menu = next(
        (m for m in menus
         if m.get("enabled", True) and str(m.get("name") or "") == "菜单"),
        None,
    )
    if main_menu is not None:
        items = collect_items_from_menu(main_menu)
        if items:
            return build_keyboard_from_items(items)

    # 退化：用各菜单名当按钮（老行为）
    valid = [
        m for m in menus
        if m.get("enabled", True)
        and m.get("name")
        and m.get("name") != "菜单"
    ]
    buttons: list[dict[str, Any]] = []
    for m in valid:
        name = str(m.get("name") or "").strip()
        if not name:
            continue
        buttons.append(_button(name, name))

    for label, cmd in SPECIAL_COMMANDS.items():
        buttons.append(_button(label, f"/{cmd}", style=STYLE_GREY))

    rows: list[dict[str, Any]] = []
    for i in range(0, len(buttons), BUTTONS_PER_ROW):
        rows.append({"buttons": buttons[i:i + BUTTONS_PER_ROW]})
        if len(rows) >= MAX_ROWS:
            break
    return {"content": {"rows": rows}}


def make_card_title(menu_name: str) -> tuple[str, str]:
    """根据菜单名生成卡片标题和副标题。

    规则：
        · menu_name 为空 或 == "菜单"（总菜单）→ 「汐糖喵の功能菜单」
        · 其它菜单（如「表情包制作」）→ 「汐糖喵の表情包制作菜单」

    Args:
        menu_name: 菜单名称

    Returns:
        (标题, 副标题)
    """
    name = str(menu_name or "").strip()

    # 总菜单 / 全局触发
    if not name or name == "菜单":
        return "汐糖喵の功能菜单", "请点击下方按钮使用汐糖喵~"

    # 具体菜单：去掉名字里多余的「菜单」二字，避免「表情包制作菜单菜单」
    clean = name
    for suffix in ("功能菜单", "菜单"):
        if clean.endswith(suffix) and len(clean) > len(suffix):
            clean = clean[: -len(suffix)].strip()
            break

    return f"汐糖喵の{clean}菜单", "请点击下方按钮使用汐糖喵~"


def build_menu_markdown() -> str:
    """菜单卡片的 markdown 内容。"""
    return f"## {MENU_TITLE}\n{MENU_SUBTITLE}"


def parse_callback(data: str) -> tuple[str, str] | None:
    """解析按钮回调数据。

    Returns:
        ("menu", "<菜单id>") 或 ("cmd", "<指令>")，无法解析返回 None
    """
    m = CALLBACK_RE.fullmatch(str(data or ""))
    if not m:
        return None
    return m.group(1), m.group(2)


async def send_button_menu(platform, group_openid: str, menus: list[dict]) -> bool:
    """发送带按钮的菜单卡片（QQ 官方机器人）。

    实现方式照 astrbot_plugin_qq_group_manage：
      复用适配器 SDK 的 HTTP session（已带鉴权），
      直接 POST /v2/groups/{group_openid}/messages

    Args:
        platform: AstrBot 平台实例（需有 client.api._http）
        group_openid: 群 openid
        menus: 菜单列表

    Returns:
        是否发送成功
    """
    import logging
    import secrets
    from urllib.parse import quote

    logger = logging.getLogger(PLUGIN_NAME)

    keyboard = build_menu_keyboard(menus)
    if not keyboard["content"]["rows"]:
        logger.warning("按钮菜单为空，跳过发送")
        return False

    # 找 SDK 的 http session
    client = getattr(platform, "client", None)
    if client is None:
        logger.warning("platform.client 不存在，无法发送按钮菜单")
        return False

    api = getattr(client, "api", None)
    if api is None:
        logger.warning("client.api 不存在，无法发送按钮菜单")
        return False

    http = getattr(api, "_http", None)
    if http is None:
        logger.warning("client.api._http 不存在，无法发送按钮菜单")
        return False

    group_id = quote(str(group_openid), safe="")
    payload = {
        "msg_type": 2,
        "markdown": {"content": build_menu_markdown()},
        "keyboard": keyboard,
        "msg_seq": secrets.randbelow(9999) + 1,
    }

    try:
        # 复用 SDK 的鉴权与 session
        await http.check_session()
        url = f"https://api.sgroup.qq.com/v2/groups/{group_id}/messages"
        async with http._session.request(
            method="POST",
            url=url,
            headers=http._headers,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            if resp.status == 200:
                logger.info("按钮菜单已发送 group=%s 按钮数=%d",
                            str(group_openid)[:12], len(keyboard["content"]["rows"]) * 2)
                return True
            body = await resp.text()
            logger.warning("发送按钮菜单失败 HTTP %s: %s", resp.status, body[:300])
            return False
    except Exception as e:  # noqa: BLE001
        logger.warning("发送按钮菜单异常: %s", e)
        return False

async def send_keyboard_only(
    platform,
    group_openid: str,
    keyboard: dict[str, Any],
    *,
    title: str = "",
    subtitle: str = "",
) -> bool:
    """只发按钮卡片（不发图片）。

    Args:
        platform: AstrBot 平台实例
        group_openid: 群 openid
        keyboard: 已构造好的 keyboard 结构
        title: markdown 标题
        subtitle: markdown 副标题

    Returns:
        是否成功
    """
    import logging
    import secrets
    from urllib.parse import quote

    logger = logging.getLogger(PLUGIN_NAME)

    if not keyboard or not keyboard.get("content", {}).get("rows"):
        return False

    client = getattr(platform, "client", None)
    if client is None:
        logger.warning("platform.client 不存在")
        return False
    api = getattr(client, "api", None)
    if api is None:
        logger.warning("client.api 不存在")
        return False
    http = getattr(api, "_http", None)
    if http is None:
        logger.warning("client.api._http 不存在")
        return False

    content = f"## {title}\n{subtitle}" if title else subtitle or "请点击下方按钮"
    group_id = quote(str(group_openid), safe="")
    payload = {
        "msg_type": 2,
        "markdown": {"content": content},
        "keyboard": keyboard,
        "msg_seq": secrets.randbelow(9999) + 1,
    }

    try:
        await http.check_session()
        url = f"https://api.sgroup.qq.com/v2/groups/{group_id}/messages"
        async with http._session.request(
            method="POST",
            url=url,
            headers=http._headers,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            if resp.status == 200:
                return True
            body = await resp.text()
            logger.warning("发送按钮失败 HTTP %s: %s", resp.status, body[:300])
            return False
    except Exception as e:  # noqa: BLE001
        logger.warning("发送按钮异常: %s", e)
        return False


async def acknowledge_interaction(platform, interaction_id: str, code: int = 0) -> None:
    """回应按钮点击（QQ 要求 3 秒内 ACK，否则客户端提示超时）。

    code: 0=accepted 1=failed 2=busy 3=duplicate 4=denied 5=admin-only
    """
    import logging
    from urllib.parse import quote

    logger = logging.getLogger(PLUGIN_NAME)
    try:
        client = getattr(platform, "client", None)
        api = getattr(client, "api", None)
        http = getattr(api, "_http", None)
        if http is None:
            return
        await http.check_session()
        url = f"https://api.sgroup.qq.com/interactions/{quote(str(interaction_id), safe='')}"
        async with http._session.request(
            method="PUT",
            url=url,
            headers=http._headers,
            json={"code": int(code)},
            timeout=aiohttp.ClientTimeout(total=5),
        ) as resp:
            if resp.status != 200:
                logger.debug("ACK 失败 HTTP %s", resp.status)
    except Exception as e:  # noqa: BLE001
        logger.debug("ACK 异常: %s", e)


def extract_button_interaction(event) -> tuple[str, str, str]:
    """从事件里提取按钮回调信息。

    AstrBot 会把 QQ 按钮点击解析成一个 ButtonInteraction 组件：
        ButtonInteraction(
            action_id="<按钮id>",
            data="<自定义数据>",          ← 我们要的
            interaction_id="<交互id>",   ← ACK 用
        )

    Returns:
        (按钮数据, interaction_id, action_id)
    """
    try:
        mobj = getattr(event, "message_obj", None)
        if mobj is None:
            return "", "", ""
        chain = getattr(mobj, "message", None) or []

        for comp in chain:
            # 按类名判断，避免导入路径变化导致失效
            cname = type(comp).__name__
            if cname != "ButtonInteraction":
                continue

            # 我们的自定义数据在 data 字段
            data = getattr(comp, "data", None)
            if isinstance(data, str):
                btn_data = data
            elif isinstance(data, dict):
                btn_data = str(data.get("data") or data)
            else:
                btn_data = ""

            # 兼容：如果 data 不是我们的格式，试 callback_data / action_id
            if btn_data and not btn_data.startswith(CALLBACK_PREFIX + ":"):
                alt = getattr(comp, "callback_data", None)
                if isinstance(alt, str) and alt.startswith(CALLBACK_PREFIX + ":"):
                    btn_data = alt
                else:
                    aid = str(getattr(comp, "action_id", "") or "")
                    if aid.startswith(CALLBACK_PREFIX + ":"):
                        btn_data = aid

            iid = str(getattr(comp, "interaction_id", "") or "")
            aid = str(getattr(comp, "action_id", "") or "")
            return btn_data, iid, aid

        return "", "", ""
    except Exception:
        return "", "", ""

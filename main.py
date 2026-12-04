import asyncio
import socket
import json
import multiprocessing
import traceback
import re
import os
import collections
from pathlib import Path
import threading
from typing import Dict, List, Optional

from astrbot.api.star import Context, Star, register
from astrbot.api import event
from astrbot.api.event import filter
from astrbot.api import logger
from astrbot.api.message_components import File, Plain

from astrbot.core.star.star_handler import star_handlers_registry, StarHandlerMetadata
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter

try:
    from . import storage
except ImportError:
    storage = None

try:
    from . import button_menu
except ImportError:
    button_menu = None


def _get_local_ip_sync():
    """获取冒烟地址（给用户访问后台用）。

    ⚠️ 踩坑记录：
      原来用 socket.connect(('8.8.8.8', 80)) 取本机 IP。
      但本插件跑在 Docker 容器里，拿到的是容器内网地址
      172.18.0.2，用户在浏览器里根本打不开。

      正确做法（按优先级）：
        ① 配置里显式指定的 public_host（用户可自己填，最可靠）
        ② 从 /proc/net/route 找默认网关，反推宿主机网段
        ③ 环境变量 HOST_LAN_IP
        ④ 最后才退回 socket 探测

    Returns:
        局域网 IP 字符串
    """
    import os
    import re as _re

    # ① 配置指定（由调用方通过 cfg 传，这里用环境变量兜底）
    env_ip = os.environ.get("CUSTOM_MENU_LAN_IP", "").strip()
    if env_ip:
        return env_ip

    # ② 从 /proc/net/route 找默认网关
    #    Docker 里网关通常是 172.18.0.1，但宿主机局域网是 192.168.x.x，
    #    所以这里读宿主机自定义路由表拿不到。
    #    改用：直接探测常见局域网段是否可达
    try:
        # 尝试连宿主机网关的非 Docker 地址
        for target in ("192.168.1.1", "192.168.0.1", "10.0.0.1"):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.settimeout(0.5)
                s.connect((target, 80))
                ip = s.getsockname()[0]
                s.close()
                # 排除 Docker 内网段
                if ip and not ip.startswith("172.") and not ip.startswith("127."):
                    return ip
            except Exception:
                continue
    except Exception:
        pass

    # ③ 环境变量
    # ④ 最后兜底：socket 探测（容器内会是 172.x）
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(2.0)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        # 如果是 Docker 内网段，改用宿主机的另一个网卡
        if ip.startswith("172."):
            try:
                hostname = socket.gethostname()
                for info in socket.getaddrinfo(hostname, None):
                    cand = info[4][0]
                    if cand.startswith("192.168.") or cand.startswith("10."):
                        return cand
            except Exception:
                pass
        return ip
    except Exception:
        return "127.0.0.1"


async def get_local_ip(): return await asyncio.to_thread(_get_local_ip_sync)


@register("astrbot_plugin_custom_menu", author="shskjw", desc="Web可视化菜单编辑器", version="1.9.1")
class CustomMenuPlugin(Star):
    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.cfg = config
        self.web_process = None
        self.log_queue = None
        self._log_consumer_task = None
        self.admins_id = context.get_config().get("admins_id", [])
        self.has_deps = False
        self.dep_error = "插件正在初始化..."
        self.trigger_keywords = ["菜单", "功能", "帮助", "指令", "列表", "说明书", "help", "menu"]
        self.regex_pattern = re.compile(
            r"(?i)(^\s*[/\.]?(菜单|功能|帮助|指令|列表|说明书|help|menu)\s*$)|"
            r"(^\s*(这个|你|bot)?\s*(怎么|如何|咋)\s*(用|使用|操作)\s*[?？]*$)|"
            r"(^\s*(你|bot)?\s*(能|会|可以|都?会)\s*(干|做|写|帮|处理|些|有)\s*(什么|啥|哪些)\s*(呢|呀|功能|作用)?\s*[?？]*$)|"
            r"(^\s*(你|bot)?\s*(有|包含|是)\s*(什么|啥|哪些)\s*(功能|作用|能力|本事)\s*[?？]*$)|"
            r"(^\s*(你|bot)?\s*(的)?\s*(功能|作用|能力)\s*(都?有|是|包含)\s*(什么|啥|哪些)\s*[?？]*$)"
        )
        self._init_task = asyncio.create_task(self._async_init())

    async def _async_init(self):
        logger.info("[CustomMenuPlugin] 开始加载资源...")
        try:
            if storage is None: raise ImportError("storage 模块加载失败")
            try:
                import PIL, imageio, numpy
            except ImportError:
                raise ImportError("缺少依赖，请安装: pip install Pillow imageio imageio-ffmpeg numpy")
            storage.plugin_storage.init_paths()
            await asyncio.to_thread(storage.plugin_storage.migrate_data)
            self.has_deps = True
            logger.info("✅ [CustomMenuPlugin] 初始化成功")
        except Exception as e:
            self.has_deps = False
            self.dep_error = f"{e.__class__.__name__}: {str(e)}"
            logger.error(f"❌ [CustomMenuPlugin] 加载失败: {self.dep_error}")

    async def on_unload(self):
        if self.web_process and self.web_process.is_alive(): self.web_process.terminate()

    def is_admin(self, event: event.AstrMessageEvent) -> bool:
        if not self.admins_id: return True
        return str(event.get_sender_id()) in [str(uid) for uid in self.admins_id]

    def _consume_logs(self):
        while self.web_process and self.web_process.is_alive():
            try:
                if self.log_queue:
                    level, msg = self.log_queue.get(timeout=0.5)
                    if level == "ERROR":
                        logger.error(f"[Web] {msg}")
                    elif level == "WARNING":
                        logger.warning(f"[Web] {msg}")
                    else:
                        logger.info(f"[Web] {msg}")
            except:
                continue

    def get_astrbot_commands(self) -> Dict[str, List[Dict[str, str]]]:
        plugin_commands = collections.defaultdict(list)
        try:
            all_stars_metadata = self.context.get_all_stars()
            all_stars_metadata = [star for star in all_stars_metadata if star.activated]
        except Exception as e:
            logger.error(f"获取插件列表失败: {e}")
            return {}

        if not all_stars_metadata: return {}

        for star in all_stars_metadata:
            plugin_name = getattr(star, "name", "未知插件")
            if plugin_name == "astrbot_plugin_custom_menu": continue

            plugin_instance = getattr(star, "star_cls", None)
            module_path = getattr(star, "module_path", None)

            if not plugin_name or not module_path: continue

            for handler in star_handlers_registry:
                if not isinstance(handler, StarHandlerMetadata): continue
                if handler.handler_module_path != module_path: continue

                command_name: Optional[str] = None
                description: Optional[str] = handler.desc

                for filter_ in handler.event_filters:
                    if isinstance(filter_, CommandFilter):
                        command_name = filter_.command_name
                        break
                    elif isinstance(filter_, CommandGroupFilter):
                        command_name = filter_.group_name
                        break

                if command_name:
                    item = {"cmd": command_name, "desc": description or ""}
                    if item not in plugin_commands[plugin_name]:
                        plugin_commands[plugin_name].append(item)

        return dict(plugin_commands)

    async def _send_smart_result(self, event_obj, path_str: str):
        try:
            path_obj = Path(path_str).resolve()
            exists = path_obj.exists()
            size_bytes = os.path.getsize(path_obj) if exists else 0
            size_mb = size_bytes / (1024 * 1024)
            logger.info(
                f"[菜单发送] 路径={path_obj.name} 存在={exists} "
                f"大小={size_mb:.2f}MB"
            )

            file_path_str = str(path_obj.resolve())

            # 阈值 15MB
            if size_mb > 15:
                logger.info(f"[菜单发送] 文件体积 ({size_mb:.2f}MB) 超过15MB，转为文件发送")
                await event_obj.send(event_obj.chain_result([
                    File(file=file_path_str, name=path_obj.name),
                    Plain(f" ⚠️ 菜单文件较大({size_mb:.1f}MB)，已转为文件形式发送。")
                ]))
                logger.info("[菜单发送] 文件发送成功")
                return

            try:
                # 尝试发送图片
                logger.info(f"[菜单发送] 尝试发送图片: {file_path_str}")
                await event_obj.send(event_obj.image_result(file_path_str))
                logger.info(f"[菜单发送] ✅ 图片发送成功: {path_obj.name}")
            except Exception as e:
                # 捕获超时或其他发送错误，尝试回退到文件模式
                err_str = str(e)
                logger.warning(f"[菜单发送] 图片发送失败: {err_str}，尝试转为文件发送")
                try:
                    await event_obj.send(event_obj.chain_result([
                        File(file=file_path_str, name=path_obj.name),
                        Plain(f" ⚠️ 图片发送超时/失败，已转为文件形式。")
                    ]))
                    logger.info("[菜单发送] ✅ 文件兜底发送成功")
                except Exception as e2:  # noqa: BLE001
                    logger.error(f"[菜单发送] 文件兜底也失败: {e2}")
        except Exception as e:
            logger.error(f"[菜单发送] 发送菜单时出错: {e}", exc_info=True)
            try:
                 # 如果 URI 方式失败，最后尝试用原始路径字符串保底
                 await event_obj.send(event_obj.image_result(path_str))
            except Exception as e3:  # noqa: BLE001
                 logger.error(f"[菜单发送] 最终保底也失败: {e3}")

    async def _generate_menu_chain(self, event_obj, specific_menus=None):
        if self._init_task and not self._init_task.done():
            try:
                await asyncio.wait_for(self._init_task, timeout=5.0)
            except:
                await event_obj.send(event_obj.plain_result("⚠️ 插件初始化超时"))
                return
        if not self.has_deps: 
            await event_obj.send(event_obj.plain_result(f"❌ 插件加载失败: {self.dep_error}"))
            return

        try:
            from .renderer.menu import render_static, render_animated
            
            # 如果没有传入指定的菜单列表，则加载全部并筛选通用菜单
            target_menus = []
            if specific_menus:
                target_menus = specific_menus
            else:
                # 加载所有启用的、且没有设置特定触发词的菜单（作为默认菜单）
                root_config = await asyncio.to_thread(storage.plugin_storage.load_config)
                menus = root_config.get("menus", [])
                target_menus = [
                    m for m in menus
                    if m.get("enabled", True) and not m.get("trigger_keywords", "").strip()
                ]

            if not target_menus:
                # 没有默认菜单时静默返回，不发送提示
                return

            for menu_data in target_menus:
                menu_id = menu_data.get("id")
                is_video_mode = (menu_data.get("bg_type") == "video")
                
                # 检查是否使用随机背景（有多张背景图配置时）
                backgrounds_list = menu_data.get("backgrounds", [])
                has_random_bg = len(backgrounds_list) > 1

                output_format_key = "png"
                if is_video_mode:
                    output_format_key = menu_data.get("video_export_format", "apng")

                try:
                    if has_random_bg and not is_video_mode:
                        # 随机背景模式：预渲染所有背景版本，随机选择一个输出
                        import random
                        
                        # 检查所有背景版本是否都已缓存
                        all_cached = True
                        cache_paths = []
                        for i, bg_name in enumerate(backgrounds_list):
                            cache_path = storage.plugin_storage.get_menu_output_cache_path(menu_id, False, "png", bg_index=i)
                            cache_paths.append(cache_path)
                            if not cache_path.exists():
                                all_cached = False
                        
                        if all_cached:
                            # 所有版本都已缓存，随机选择一个
                            chosen_path = random.choice(cache_paths)
                            logger.info(f"✅ 从随机背景缓存发送: {menu_data.get('name')} ({chosen_path.name})")
                            await self._send_smart_result(event_obj, str(chosen_path))
                            continue
                        
                        # 需要渲染缺失的版本
                        logger.info(f"渲染菜单随机背景版本: {menu_data.get('name')} (共{len(backgrounds_list)}个背景)")
                        for i, bg_name in enumerate(backgrounds_list):
                            cache_path = cache_paths[i]
                            if cache_path.exists():
                                continue
                            # 创建一个临时的menu_data，指定单个背景
                            temp_menu_data = menu_data.copy()
                            temp_menu_data["background"] = bg_name
                            temp_menu_data["backgrounds"] = []  # 清空列表，使用单个背景
                            img = await asyncio.to_thread(render_static, temp_menu_data)
                            await asyncio.to_thread(img.save, cache_path)
                            logger.info(f"  ✅ 已缓存背景 {i+1}/{len(backgrounds_list)}: {bg_name}")
                        
                        # 随机选择一个输出
                        chosen_path = random.choice(cache_paths)
                        logger.info(f"✅ 随机选择发送: {chosen_path.name}")
                        await self._send_smart_result(event_obj, str(chosen_path))
                        continue
                    
                    # 非随机背景模式
                    cache_path = storage.plugin_storage.get_menu_output_cache_path(menu_id, is_video_mode,
                                                                                   output_format_key)

                    if cache_path.exists():
                        logger.info(f"✅ 从缓存发送: {menu_data.get('name')}")
                        await self._send_smart_result(event_obj, str(cache_path))
                        continue

                    logger.info(f"渲染菜单: {menu_data.get('name')} (模式: {'动画' if is_video_mode else '静态'})")

                    if is_video_mode:
                        result_path = await asyncio.to_thread(render_animated, menu_data, cache_path)
                        if result_path and result_path.exists():
                            await self._send_smart_result(event_obj, str(result_path))
                        else:
                            await event_obj.send(event_obj.plain_result(f"❌ 动态菜单 {menu_data.get('name')} 渲染失败，请检查视频源。"))
                    else:
                        img = await asyncio.to_thread(render_static, menu_data)
                        await asyncio.to_thread(img.save, cache_path)
                        await self._send_smart_result(event_obj, str(cache_path))

                except Exception as e:
                    logger.error(f"渲染失败: {traceback.format_exc()}")
                    await event_obj.send(event_obj.plain_result(f"❌ 渲染错误: {e}"))
                    continue
        except Exception as e:
            logger.error(f"生成菜单流程异常: {e}")
            await event_obj.send(event_obj.plain_result(f"❌ 系统内部错误: {e}"))

    # ══════════════════════════════════════════════════════════════
    # 按钮菜单（QQ 官方机器人专用）
    # ══════════════════════════════════════════════════════════════

    def _is_qq_official(self, event: event.AstrMessageEvent) -> bool:
        """判断是不是 QQ 官方机器人平台。"""
        try:
            pname = str(event.get_platform_name() or "")
        except Exception:
            return False
        return pname in ("qq_official", "qq_official_webhook")

    async def _send_buttons_for_menus(
        self,
        event: event.AstrMessageEvent,
        menus: list[dict] | None,
    ) -> None:
        """发送按钮卡片。

        Args:
            menus: 要发按钮的菜单列表；None 表示用「菜单」总菜单。
        """
        if button_menu is None:
            return
        if not self._is_qq_official(event):
            return

        try:
            platform = self._get_platform(event)
            group_openid = self._get_group_openid(event)
            if platform is None or not group_openid:
                return

            # 收集功能项 + 确定卡片标题
            #
            # 标题规则（照用户需求）：
            #   · 触发具体菜单（如「表情包制作」）→ 标题 = 该菜单名
            #     显示「汐糖喵の表情包制作菜单」
            #   · 触发全局（发「菜单」）→ 标题 = 功能菜单（总菜单）
            items: list[dict] = []
            menu_name = ""

            if menus:
                for m in menus:
                    items.extend(button_menu.collect_items_from_menu(m))
                    # 取第一个有名字的菜单当作标题
                    if not menu_name:
                        menu_name = str(m.get("name") or "").strip()

            if not items:
                # 兜底用总菜单
                try:
                    cfg = await asyncio.to_thread(storage.plugin_storage.load_config)
                    all_menus = cfg.get("menus", [])
                    main_menu = next(
                        (m for m in all_menus
                         if m.get("enabled", True) and str(m.get("name") or "") == "菜单"),
                        None,
                    )
                    if main_menu is not None:
                        items = button_menu.collect_items_from_menu(main_menu)
                        if not menu_name:
                            menu_name = str(main_menu.get("name") or "").strip()
                except Exception as e:  # noqa: BLE001
                    logger.debug("[ButtonMenu] 读配置失败: %s", e)

            if not items:
                logger.debug("[ButtonMenu] 没有功能项可做按钮")
                return

            # 标题：
            #   · 全局触发（menu_name 为空或就是「菜单」）→ 「汐糖喵の功能菜单」
            #   · 具体菜单触发 → 「汐糖喵のXXX菜单」
            title, subtitle = button_menu.make_card_title(menu_name)

            keyboard = button_menu.build_keyboard_from_items(items)
            if not keyboard["content"]["rows"]:
                logger.debug("[ButtonMenu] 键盘为空，跳过")
                return

            ok = await button_menu.send_keyboard_only(
                platform, group_openid, keyboard,
                title=title,
                subtitle=subtitle,
            )
            if ok:
                logger.info(
                    "[ButtonMenu] 按钮已发送（%s，%d 个功能项）", title, len(items)
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("[ButtonMenu] 发送按钮失败: %s", e)

    async def _try_button_menu(self, event: event.AstrMessageEvent, msg: str) -> bool:
        """尝试用按钮菜单处理消息。

        Returns:
            True  已处理（调用方应直接 return，不再走图片菜单）
            False 不处理（继续走原有图片菜单逻辑）
        """
        if not self._is_qq_official(event):
            return False

        # 注入的事件不再走按钮分支（否则死循环）
        if getattr(event, "_cm_injected", False):
            logger.debug("[ButtonMenu] 跳过注入事件")
            return False

        # ── ② 发送「图片菜单 + 按钮卡片」──
        #
        # 用户要求两者一起发：
        #   ① 原来的菜单图片（视觉好看，能看全所有功能）
        #   ② 按钮卡片（可点击，方便操作）
        # 顺序：先图片后卡片，这样卡片在图片下面，手指够得着。
        if msg not in self.trigger_keywords:
            return False
        if msg not in ("菜单", "功能", "帮助"):
            # 只有这三个核心词走「图片+按钮」，其它触发词走原图片
            return False

        try:
            root_config = await asyncio.to_thread(storage.plugin_storage.load_config)
            all_menus = root_config.get("menus", [])
        except Exception as e:  # noqa: BLE001
            logger.error(f"[ButtonMenu] 读取菜单配置失败: {e}")
            return False

        platform = self._get_platform(event)
        group_openid = self._get_group_openid(event)
        if platform is None or not group_openid:
            # 不是 QQ 官方群，回退纯图片
            return False

        # ① 先发「总菜单图」——只发一张，不要发 10 张！
        #
        # 背景（踩坑记录）：
        #   一开始把 10 个菜单全渲染发送，结果一次推 10 张图、
        #   每张约 3MB，共 30MB。QQ 官方机器人有严格消息限流，
        #   绝大部分被静默丢弃，用户看起来就像「什么都没收到」。
        #
        # 正确做法：
        #   只发「总菜单」那张图（名字就叫「菜单」的那个，
        #   内容正好是 10 个功能的缩略总览），
        #   再加上按钮卡片，一张图 + 一个卡片，清爽不超限。
        image_ok = False
        try:
            main_menu = next(
                (m for m in all_menus
                 if m.get("enabled", True) and str(m.get("name") or "") == "菜单"),
                None,
            )
            if main_menu is None:
                # 兜底：没有叫「菜单」的就取第一个启用的
                main_menu = next(
                    (m for m in all_menus if m.get("enabled", True) and m.get("name")),
                    None,
                )

            if main_menu is None:
                logger.warning("[ButtonMenu] 没有可渲染的总菜单")
            else:
                logger.info(f"[ButtonMenu] 发送总菜单图: {main_menu.get('name')}")
                await self._generate_menu_chain(event, specific_menus=[main_menu])
                image_ok = True
                logger.info("[ButtonMenu] 总菜单图已发送")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[ButtonMenu] 总菜单图发送失败: {e}", exc_info=True)

        # ② 再发按钮卡片
        #    按钮内容 = 总菜单里的「功能项」
        #    按钮文字 = 功能名称，点击发送 = 功能指令
        await asyncio.sleep(0.6)
        card_ok = False
        try:
            items = button_menu.collect_items_from_menu(main_menu) if main_menu else []
            if not items:
                # 兜底：从所有菜单收集
                for m in all_menus:
                    if m.get("enabled", True):
                        items.extend(button_menu.collect_items_from_menu(m))

            if items:
                keyboard = button_menu.build_keyboard_from_items(items)
                # 发「菜单」时 menu_name 是「菜单」→ 标题为「汐糖喵の功能菜单」
                _title, _subtitle = button_menu.make_card_title(
                    str(main_menu.get("name") or "") if main_menu else ""
                )
                card_ok = await button_menu.send_keyboard_only(
                    platform, group_openid, keyboard,
                    title=_title,
                    subtitle=_subtitle,
                )
                if card_ok:
                    logger.info(f"[ButtonMenu] 按钮卡片已发送（{_title}，{len(items)} 个功能项）")
                else:
                    logger.warning("[ButtonMenu] 按钮卡片发送失败")
            else:
                logger.warning("[ButtonMenu] 没有功能项可做按钮")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[ButtonMenu] 按钮卡片发送异常: {e}")

        if image_ok or card_ok:
            try:
                event.stop_event_propagation()
            except Exception:
                pass
            return True
        return False

    def _get_platform(self, event: event.AstrMessageEvent):
        """拿平台实例。"""
        try:
            pid = str(event.get_platform_id() or "")
            if pid:
                return self.context.get_platform_inst(pid)
        except Exception:
            pass
        return None

    def _get_group_openid(self, event: event.AstrMessageEvent) -> str:
        """拿群 openid。"""
        try:
            gid = str(event.get_group_id() or "")
            return gid
        except Exception:
            return ""

    async def _inject_text(self, event: event.AstrMessageEvent, text: str) -> None:
        """模拟用户发出一条文字消息，让插件自己按触发词去匹配。

        做法：克隆当前事件，把 message_str 改成 text，
        清掉 ButtonInteraction 组件（避免又被当成按钮回调），
        然后塞回 AstrBot 事件队列。

        Returns:
            无（失败时给用户提示）
        """
        import copy

        try:
            logger.info(f"[ButtonMenu] 注入文字事件: {text!r}")

            # ⚠️ 必须深拷贝 message_obj，否则改的是同一个对象：
            #    原事件还在管线里，把它污染了会引发连锁问题。
            new_event = copy.copy(event)
            try:
                mobj = getattr(event, "message_obj", None)
                if mobj is not None:
                    new_mobj = copy.copy(mobj)
                    # 清掉按钮组件（关键！否则会被 button_action 再次捕获 → 死循环）
                    chain = getattr(mobj, "message", None) or []
                    new_mobj.message = [
                        c for c in chain if type(c).__name__ != "ButtonInteraction"
                    ]
                    new_mobj.message_str = text
                    new_mobj.raw_message = None      # 彻底断掉按钮原始数据
                    new_event.message_obj = new_mobj
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[ButtonMenu] 深拷贝事件失败: {e}")

            # 改消息文本
            try:
                new_event.message_str = text
            except Exception:
                pass

            # 打标记：这个事件是按钮注入的，按钮处理器直接跳过
            try:
                setattr(new_event, "_cm_injected", True)
            except Exception:
                pass

            # 塞回事件队列
            queue = self.context.get_event_queue()
            if queue is not None:
                await queue.put(new_event)
                logger.info(f"[ButtonMenu] ✅ 已注入文字事件: {text!r}")
            else:
                logger.warning("[ButtonMenu] 事件队列不可用")
                await event.send(event.plain_result(f"请手动发送：{text}"))
        except Exception as e:  # noqa: BLE001
            logger.exception("[ButtonMenu] 注入文字事件失败")
            try:
                await event.send(event.plain_result(f"请手动发送：{text}"))
            except Exception:
                pass

    async def _run_command(self, event: event.AstrMessageEvent, command: str) -> None:
        """从一个按钮回调里触发某个指令（如「查询系统状态」→ /状态）。

        实现：克隆当前事件对象，把 message_str 改成 /命令，
        然后塞回 AstrBot 的事件队列，让正常管线去处理。
        这样指令的权限、冷却等逻辑全部复用，不需要特殊处理。
        """
        import copy

        try:
            cmd_text = f"/{command}"
            logger.info(f"[ButtonMenu] 按钮触发指令: {cmd_text}")

            # 克隆事件（深拷贝 message_obj，彻底隔离按钮组件）
            new_event = copy.copy(event)
            try:
                mobj = getattr(event, "message_obj", None)
                if mobj is not None:
                    new_mobj = copy.copy(mobj)
                    chain = getattr(mobj, "message", None) or []
                    new_mobj.message = [
                        c for c in chain if type(c).__name__ != "ButtonInteraction"
                    ]
                    new_mobj.message_str = cmd_text
                    new_mobj.raw_message = None
                    new_event.message_obj = new_mobj
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[ButtonMenu] 深拷贝事件失败: {e}")

            # 改消息内容
            try:
                new_event.message_str = cmd_text
            except Exception:
                pass

            # 打标记，按钮处理器跳过
            try:
                setattr(new_event, "_cm_injected", True)
            except Exception:
                pass

            # 塞回事件队列
            queue = self.context.get_event_queue()
            if queue is not None:
                await queue.put(new_event)
                logger.info(f"[ButtonMenu] 已注入指令事件到队列: {cmd_text}")
            else:
                logger.warning("[ButtonMenu] 事件队列不可用，无法触发指令")
                await event.send(event.plain_result(f"请直接发送 {cmd_text} 指令"))
        except Exception as e:  # noqa: BLE001
            logger.exception("[ButtonMenu] 触发指令失败")
            try:
                await event.send(event.plain_result(f"请直接发送 /{command} 指令"))
            except Exception:
                pass

    # ══════════════════════════════════════════════════════════════
    # 按钮点击处理器（必须用 @filter.button_action 注册！）
    #
    # ⚠️ 血泪教训：
    #   AstrBot 的 waking_check 阶段有一道硬性过滤——
    #       if event.is_button_interaction() and not any(
    #           isinstance(f, ButtonActionFilter) for f in handler.event_filters
    #       ):
    #           continue
    #   也就是说：**按钮点击事件只会分发给带 ButtonActionFilter 的处理器**。
    #   写在 event_message_type(ALL) 里的代码永远收不到按钮点击，
    #   表现为「点了按钮显示操作成功，但插件毫无反应」。
    #   必须用 @filter.button_action() 单独注册一个处理器。
    # ══════════════════════════════════════════════════════════════

    @filter.button_action()
    async def on_menu_button_click(self, event: event.AstrMessageEvent):
        """处理按钮菜单的点击。"""
        # ⚠️ 防重入：
        #   注入的事件是从按钮事件 copy 出来的，如果没清干净
        #   ButtonInteraction 组件，会被这里再次捕获 → 死循环
        #   （实测每 0.1 秒重复一次，瞬间刷满日志）。
        if getattr(event, "_cm_injected", False):
            logger.debug("[ButtonMenu] 跳过注入事件的按钮回调")
            return

        if button_menu is None:
            return
        if not self._is_qq_official(event):
            return

        cb, iid, aid = button_menu.extract_button_interaction(event)
        logger.info(f"[ButtonMenu] 收到按钮点击 data={cb[:50]!r} iid={iid[:12]}")
        if not cb:
            logger.warning("[ButtonMenu] 按钮点击没有取到数据")
            return

        parsed = button_menu.parse_callback(cb)
        if parsed is None:
            logger.warning(f"[ButtonMenu] 无法解析回调数据: {cb!r}")
            return

        kind, value = parsed
        logger.info(f"[ButtonMenu] 回调 kind={kind} value={value[:40]}")

        # ACK，避免客户端转圈
        platform = self._get_platform(event)
        if platform is not None and iid:
            await button_menu.acknowledge_interaction(platform, iid, 0)

        if kind == "cmd":
            await self._run_command(event, value)
            return

        if kind == "menu":
            # 查菜单名，注入对应触发词，走插件原生匹配流程
            try:
                root_config = await asyncio.to_thread(storage.plugin_storage.load_config)
                all_menus = root_config.get("menus", [])
                target = next(
                    (m for m in all_menus if str(m.get("id")) == value), None
                )
                if target is None:
                    logger.warning(f"[ButtonMenu] 找不到菜单 id={value}")
                    await event.send(event.plain_result("找不到该菜单，请重新发送「菜单」"))
                    return

                menu_name = str(target.get("name") or "").strip()
                tk = str(target.get("trigger_keywords") or "").strip()
                first_kw = ""
                if tk:
                    parts = [x.strip() for x in re.split(r"[,，;；\s]+", tk) if x.strip()]
                    first_kw = parts[0] if parts else ""
                inject_text = first_kw or menu_name

                logger.info(f"[ButtonMenu] 按钮「{menu_name}」→ 注入文字「{inject_text}」")
                await self._inject_text(event, inject_text)
            except Exception as e:  # noqa: BLE001
                logger.exception("[ButtonMenu] 处理菜单按钮失败")
                await event.send(event.plain_result(f"处理失败: {e}"))

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def menu_smart_check(self, event: event.AstrMessageEvent, *args, **kwargs):
        msg = event.message_str.strip()

        # ══════════════════════════════════════════════════════════
        # 0. 按钮菜单（仅 QQ 官方机器人）
        #    照 astrbot_plugin_qq_group_manage 的做法：
        #    发一张 markdown 卡片 + 键盘按钮，用户点击按钮触发菜单。
        #    「菜单」「功能」「帮助」等触发词走按钮卡片，
        #    而不是原来的图片菜单。
        # ══════════════════════════════════════════════════════════
        # ⚠️ 注意：按钮点击事件（ButtonInteraction）的 message_str 是【空字符串】！
        #    QQ 官方适配器里 abm.message_str = ""，所以不能写 if msg。
        #    必须无条件先检查按钮回调，否则点击按钮时这里直接跳过，
        #    表现为「点了按钮显示操作成功，但没有任何反应」。
        if button_menu is not None:
            try:
                handled = await self._try_button_menu(event, msg)
                if handled:
                    return
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[ButtonMenu] 处理失败，回退图片菜单: {e}")

        if not msg: return

        # 1. 加载所有菜单配置
        try:
            root_config = await asyncio.to_thread(storage.plugin_storage.load_config)
            all_menus = root_config.get("menus", [])
            enabled_menus = [m for m in all_menus if m.get("enabled", True)]
        except Exception as e:
            logger.error(f"读取配置失败: {e}")
            return

        # 2. 优先检测：特定触发词菜单
        matched_specific_menus = []
        for m in enabled_menus:
            triggers_str = m.get("trigger_keywords", "")
            if triggers_str:
                # 支持逗号、分号、空格分隔
                triggers = [t.strip() for t in re.split(r'[,，;；\s]+', triggers_str) if t.strip()]
                if msg in triggers:
                    matched_specific_menus.append(m)

        # 3. 如果匹配到特定菜单，则只发送这些菜单，不检测全局正则
        if matched_specific_menus:
            if hasattr(event, "stop_event_propagation"): event.stop_event_propagation()
            await self._generate_menu_chain(event, specific_menus=matched_specific_menus)
            # ✨ 每个菜单触发后都补发按钮卡片（照用户需求）
            await self._send_buttons_for_menus(event, matched_specific_menus)
            return

        # 4. 如果没有匹配到特定菜单，则检测全局 Regex
        if self.regex_pattern.search(msg):
            if hasattr(event, "stop_event_propagation"): event.stop_event_propagation()
            # 传入 None 让 _generate_menu_chain 内部去筛选默认菜单 (即 trigger_keywords 为空的)
            await self._generate_menu_chain(event, specific_menus=None)
            # ✨ 全局触发也补发按钮（用总菜单的功能项）
            await self._send_buttons_for_menus(event, None)

    @filter.command("开启后台")
    async def start_web_cmd(self, event: event.AstrMessageEvent):
        if not self.is_admin(event): return
        if self.web_process and self.web_process.is_alive(): yield event.plain_result("⚠️ 后台已运行"); return

        ctx = multiprocessing.get_context('spawn')
        status_q, self.log_queue = ctx.Queue(), ctx.Queue()

        yield event.plain_result("🚀 正在启动后台...(首次启动可能需要20-30秒)")

        command_data = self.get_astrbot_commands()

        try:
            from .web_server import run_server
            if not storage.plugin_storage.data_dir: storage.plugin_storage.init_paths()
            self.web_process = ctx.Process(target=run_server, args=(dict(self.cfg), status_q, self.log_queue,
                                                                    str(storage.plugin_storage.data_dir), command_data),
                                           daemon=True)
            self.web_process.start()
            self._log_consumer_task = threading.Thread(target=self._consume_logs, daemon=True)
            self._log_consumer_task.start()
            msg = "TIMEOUT"
            # Windows spawn 模式启动较慢，增加超时到30秒
            for i in range(60):
                if not status_q.empty(): msg = status_q.get(); break
                if not self.web_process.is_alive(): msg = "DIED"; break
                await asyncio.sleep(0.5)
            if msg == "SUCCESS":
                # 对外地址优先级：
                #   ① 配置里的 public_host（用户显式填的局域网 IP，最可靠）
                #   ② 自动探测（Docker 里可能拿到 172.x 内网地址）
                public_host = str(self.cfg.get("public_host") or "").strip()
                if public_host:
                    ip = public_host
                elif self.cfg.get("web_host") == "127.0.0.1":
                    ip = "127.0.0.1"
                else:
                    ip = await get_local_ip()
                port = self.cfg.get("web_port", 9876)
                token = self.cfg.get("web_token")
                yield event.plain_result(
                    f"🚀 正在启动后台... ✅ 启动成功!\n"
                    f"地址: http://{ip}:{port}/\n"
                    f"密钥: {token}"
                )
            else:
                yield event.plain_result(f"❌ 启动失败: {msg}")
        except Exception as e:
            yield event.plain_result(f"❌ 异常: {e}")

    @filter.command("关闭后台")
    async def stop_web_cmd(self, event: event.AstrMessageEvent):
        if not self.is_admin(event): return
        if self.web_process: self.web_process.terminate(); self.web_process = None
        yield event.plain_result("✅ 后台已关闭")
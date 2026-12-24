import asyncio
import re
import threading
import time
from datetime import datetime
from typing import Any

from apscheduler.triggers.cron import CronTrigger
from pydantic import BaseModel, Field

from app.chain.mediaserver import MediaServerChain
from app.chain.subscribe.facade import SubscribeChain
from app.db.oper.subscribe import SubscribeOper
from app.db.oper.subscribehistory import SubscribeHistoryOper
from app.modules.themoviedb.tmdbapi import TmdbApi
from app.schemas.query import (
    QueryPageRequest,
    QuerySort,
    QuerySortDirection,
    QuerySortField,
    SubscriptionHistoryFilter,
    SubscriptionHistorySnapshot,
)
from app.schemas.types import EventType, MediaSource, MediaType, MessageType
from app.sdk.config import global_vars
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.media import MediaInfo, normalize_media_source
from app.sdk.plugin.base import _PluginBase
from app.sdk.services import ServiceConfigHelper

try:
    from app.application.messaging.plugin import plugin_input_interaction_manager
except Exception:
    try:
        from app.helper.interaction import plugin_input_interaction_manager
    except Exception:
        plugin_input_interaction_manager = None

from .interactive import (
    BACK_WORDS,
    CANCEL_WORDS,
    CONFIRM_WORDS,
    InteractiveSession,
    build_inline_buttons,
    build_movie_marker,
    build_notification_hint,
    build_tv_marker,
    format_subscribe_receipt,
    parse_custom_quality_input,
    parse_followup_command,
    parse_plain_text_trigger,
    render_best_version_prompt,
    render_config_menu,
    render_filter_groups_prompt,
    render_help_text,
    render_pending_list,
    render_quality_prompt,
    render_save_path_prompt,
    render_season_prompt,
    render_start_episode_prompt,
)


class FollowUpConfig(BaseModel):
    """续作跟进插件配置"""

    # 插件开关
    enabled: bool = False
    # 提前提醒天数
    after_days: int = Field(default=2, ge=1, le=30)
    # 系列检查年限
    threshold_years: int = Field(default=15, ge=2, le=50)
    # cron 表达式
    cron: str = ""
    # 单次运行开关
    onlyonce: bool = False
    # 检查订阅历史
    check_sub_history: bool = True
    # 媒体库
    libraries: list[str] = []
    # 交互会话超时时间（秒）
    session_timeout: int = Field(default=300, ge=60, le=1800)


class FollowUp(_PluginBase):
    # 插件名称
    plugin_name = "续作跟进"
    # 插件描述
    plugin_desc = "根据媒体库或订阅历史检查系列续作并支持交互式订阅"
    # 插件图标
    plugin_icon = ""
    # 插件版本
    plugin_version = "3.1.0"
    # 插件作者
    plugin_author = "Attente"
    # 作者主页
    author_url = "https://github.com/wikrin"
    # 插件配置项ID前缀
    plugin_config_prefix = "followup_"
    # 加载顺序
    plugin_order = 99
    # 可使用的用户级别
    auth_level = 2

    # 私有属性
    _last_request_time = 0
    _request_lock = asyncio.Lock()
    _min_interval = 0.025

    # 配置
    config: FollowUpConfig | None = None

    def init_plugin(self, config: dict = None):
        # 停止现有任务
        self.stop_service()
        self.load_config(config)

        self.tmdbapi = TmdbApi()
        self._session_lock = threading.RLock()
        self._sessions: dict[str, InteractiveSession] = {}

        if self.config.onlyonce:
            self.schedule_once()
            # 关闭一次性开关
            self.config.onlyonce = False
            self.__update_config()

    def load_config(self, config: dict):
        """加载配置"""
        self.config = FollowUpConfig(**config) if config else FollowUpConfig()

    def schedule_once(self):
        logger.info("续作跟进，立即运行一次")
        return asyncio.run_coroutine_threadsafe(self.follow_up(), global_vars.loop)

    def __update_config(self):
        """更新配置"""
        self.update_config(self.config.model_dump())

    def _ensure_session_store(self):
        if not hasattr(self, "_session_lock") or self._session_lock is None:
            self._session_lock = threading.RLock()
        if not hasattr(self, "_sessions") or self._sessions is None:
            self._sessions = {}

    def get_form(self):
        # 获取所有启用的媒体服务器及其库信息
        mediaservers = ServiceConfigHelper.get_mediaserver_configs() or []
        libraryitems = [
            {"title": library.name, "value": library.id, "subtitle": mediaserver.name}
            for mediaserver in mediaservers
            if mediaserver and mediaserver.enabled
            for library in (MediaServerChain().librarys(mediaserver.name) or [])
        ]

        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 4},
                                "content": [
                                    {
                                        "component": "VCronField",
                                        "props": {
                                            "model": "cron",
                                            "label": "执行周期",
                                            "placeholder": "5位cron表达式，留空自动",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "onlyonce",
                                            "label": "立即运行一次",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "check_sub_history",
                                            "label": "检查订阅历史",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "after_days",
                                            "label": "提前提醒(天)",
                                            "type": "number",
                                            "min": 1,
                                            "max": 30,
                                            "step": 1,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "threshold_years",
                                            "label": "检查年限",
                                            "placeholder": "超出年限不再检查",
                                            "type": "number",
                                            "min": 2,
                                            "max": 50,
                                            "step": 1,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "session_timeout",
                                            "label": "交互超时(秒)",
                                            "placeholder": "默认300秒",
                                            "type": "number",
                                            "min": 60,
                                            "max": 1800,
                                            "step": 30,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 12},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "libraries",
                                            "label": "选择媒体库",
                                            "chips": True,
                                            "multiple": True,
                                            "clearable": True,
                                            "items": libraryitems,
                                            "item-props": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                ],
            },
        ], {
            "enabled": False,
            "after_days": 2,
            "threshold_years": 15,
            "cron": "",
            "onlyonce": False,
            "check_sub_history": True,
            "libraries": [],
            "session_timeout": 300,
        }

    def get_service(self) -> list[dict]:
        """注册插件公共服务"""
        if self.config and self.config.enabled:
            trigger = (
                CronTrigger.from_crontab(self.config.cron)
                if self.config.cron
                else "interval"
            )
            kwargs = {"hours": 24} if not self.config.cron else {}
            return [
                {
                    "id": "FollowUp",
                    "name": "续作跟进",
                    "trigger": trigger,
                    "func": self.follow_up,
                    "kwargs": kwargs,
                }
            ]
        return []

    def stop_service(self):
        """退出插件"""
        self._ensure_session_store()
        with self._session_lock:
            for session in list(self._sessions.values()):
                self._disarm_input_session(session)
            self._sessions.clear()

    def get_api(self):
        pass

    def get_command(self):
        return [
            {
                "cmd": "/follow_up",
                "event": EventType.PluginAction,
                "desc": "续作跟进检查",
                "category": "订阅",
                "data": {"action": "follow_up"},
            },
            {
                "cmd": "/fu",
                "event": EventType.PluginAction,
                "desc": "续作交互订阅",
                "category": "订阅",
                "data": {"action": "follow_up_ui"},
            },
        ]

    def get_page(self):
        pass

    def get_state(self):
        return bool(self.config and self.config.enabled)

    # =========================================================================
    # 事件入口：远程命令 / 按钮回调 / 插件输入会话 / 微信文本快捷触发
    # =========================================================================

    @eventmanager.register(EventType.PluginAction)
    def action_event_handler(self, event: Event):
        """远程命令处理（/follow_up 与 /fu）"""
        event_data = event.event_data
        if not event_data:
            return
        action = event_data.get("action")
        if action not in {"follow_up", "follow_up_ui"}:
            return

        channel = event_data.get("channel")
        source = event_data.get("source")
        userid = event_data.get("user")
        username = event_data.get("username")
        arg_str = (event_data.get("arg_str") or "").strip()

        if action == "follow_up" and not arg_str:
            self._run_scan_command(channel=channel, source=source, userid=userid)
            return

        self._handle_followup_command(
            arg_str=arg_str,
            channel=channel,
            source=source,
            userid=userid,
            username=username,
        )

    @eventmanager.register(EventType.MessageAction)
    def message_action(self, event: Event):
        """处理消息按钮回调及插件输入会话（plugin_input）"""
        event_data = event.event_data
        if not event_data or event_data.get("plugin_id") != self.__class__.__name__:
            return

        raw_text = event_data.get("text") or ""
        channel = event_data.get("channel")
        source = event_data.get("source")
        userid = event_data.get("userid")
        username = event_data.get("username")
        original_message_id = event_data.get("original_message_id")
        original_chat_id = event_data.get("original_chat_id") or event_data.get("chat_id")

        if raw_text.startswith("plugin_input|"):
            input_text = event_data.get("input_text") or ""
            self._handle_session_input(
                text=input_text,
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                chat_id=original_chat_id,
            )
            return

        if raw_text.startswith("plugin_input_cancel|") or raw_text.startswith(
            "plugin_input_expired|"
        ):
            self._clear_user_session(userid, disarm=False)
            return

        text_parts = raw_text.split("|", 1)
        if len(text_parts) < 2:
            return
        action, _key = text_parts

        if action == "add":
            self._handle_add(
                channel, source, userid, original_message_id, original_chat_id, _key
            )
        elif action == "cfg":
            self._enter_config_mode_by_key(
                _key=_key,
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                chat_id=original_chat_id,
            )
        elif action == "skip":
            self._handle_skip(
                channel, source, userid, original_message_id, original_chat_id, _key
            )
        elif action in {"mute", "ignore"}:
            self._handle_mute(
                channel, source, userid, original_message_id, original_chat_id, _key
            )

    @eventmanager.register(EventType.UserMessage)
    def user_message_handler(self, event: Event):
        """微信/企业微信文本快捷触发与会话兜底"""
        if not self.get_state():
            return
        event_data = event.event_data
        if not event_data:
            return
        text = (event_data.get("text") or "").strip()
        if not text:
            return

        channel = event_data.get("channel")
        source = event_data.get("source")
        userid = event_data.get("userid") or event_data.get("user")
        username = event_data.get("username")
        chat_id = event_data.get("chat_id")
        if userid is None or userid == "":
            return

        triggered, arg_str = parse_plain_text_trigger(text)
        if triggered:
            self._handle_followup_command(
                arg_str=arg_str,
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                chat_id=chat_id,
            )
            return

        if plugin_input_interaction_manager is None:
            session = self._get_active_session(userid)
            if session:
                self._handle_session_input(
                    text=text,
                    channel=channel,
                    source=source,
                    userid=userid,
                    username=username,
                    chat_id=chat_id,
                )

    # =========================================================================
    # 扫描与通知逻辑
    # =========================================================================

    def _run_scan_command(self, channel=None, source=None, userid=None):
        self.post_message(
            channel=channel,
            source=source,
            title="【续作跟进】开始执行 ...",
            userid=userid,
        )
        try:
            future = self.schedule_once()
            future.result()
            pending_count = len(self.list_pending_items())
            extra = (
                f"当前共有 {pending_count} 项待确认续作，回复 /fu 可查看并交互订阅。"
                if pending_count
                else "暂未发现新的待确认续作。"
            )
            result_msg = {"title": "【续作跟进】执行完成", "text": extra}
        except Exception as e:
            logger.error(f"执行续作跟进任务出错: {e!s}")
            result_msg = {"title": "【续作跟进】执行失败", "text": f"错误信息: {e!s}"}

        self.post_message(
            channel=channel,
            source=source,
            userid=userid,
            **result_msg,
        )

    async def _fetch_tmdb_info(self, mtype: str, tmdbid: str) -> dict | None:
        async with self._request_lock:
            now = time.time()
            elapsed = now - self._last_request_time
            if elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)
            self._last_request_time = time.time()

        try:
            if mtype == MediaType.MOVIE.value:
                if details := await self.tmdbapi.movie.async_details(tmdbid):
                    rel_date = details.get("release_date") or ""
                    return {
                        "title_year": f"{details.get('title')} ({rel_date[:4]})",
                        "type": MediaType.MOVIE,
                        "tmdb_id": tmdbid,
                        "release_date": rel_date,
                        "belongs_to_collection": details.get("belongs_to_collection"),
                    }
            elif mtype == MediaType.TV.value and (
                details := await self.tmdbapi.tv.async_details(tmdbid)
            ):
                first_air = details.get("first_air_date") or ""
                return {
                    "title_year": f"{details.get('name')} ({first_air[:4]})",
                    "type": MediaType.TV,
                    "tmdb_id": tmdbid,
                    "last_air_date": details.get("last_air_date"),
                    "next_episode_to_air": details.get("next_episode_to_air"),
                }
            return None
        except Exception as e:
            logger.debug(f"获取TMDB信息失败 ({mtype} {tmdbid}): {e}")
            return None

    async def follow_up(self):
        _ignore = self.get_ignore_keys()
        collections = self.get_collections()
        his = self._need_follow_up(_ignore, collections)
        if not his:
            logger.info("没有需要跟进的媒体项。")
            return

        await self._filter_media(his, _ignore, collections)

        if collections:
            self.collection_follow_up(collections, _ignore)

        self.save_collections(collections)
        logger.info("续作跟进执行完成。")

    async def _filter_media(
        self,
        his: set[tuple[str, str]],
        _ignore: set[tuple[str, str]],
        collections: dict[str, dict],
    ):
        logger.info(f"开始对 {len(his)} 个条目进行预检...")

        tasks = [self._fetch_tmdb_info(mtype, tmdbid) for mtype, tmdbid in his]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        items_for_full_recognition = []
        _collection_ids = set()
        his_list = list(his)

        for i, min_info in enumerate(results):
            key = his_list[i]

            if isinstance(min_info, Exception):
                logger.debug(f"获取TMDB信息失败 ({key}): {min_info}")
                continue

            if not min_info:
                continue

            if not min_info.get("belongs_to_collection"):
                air_date = min_info.get("last_air_date") or min_info.get("release_date")
                if air_date and not self.is_date_in_range(
                    air_date, datetime.now(), 365 * self.config.threshold_years
                ):
                    logger.info(
                        f"{key} {min_info['title_year']} 已超过设定年限: {self.config.threshold_years} 年，不再跟进"
                    )
                    _ignore.add(key)
                    self.update_ignore_keys(key)
                    continue

            if min_info["type"] == MediaType.TV:
                next_episode = min_info.get("next_episode_to_air")
                if next_episode and self.is_date_in_range(
                    next_episode.get("air_date"), threshold_days=self.config.after_days
                ):
                    items_for_full_recognition.append(key)

            elif min_info["type"] == MediaType.MOVIE:
                collection = min_info.get("belongs_to_collection")
                if collection and collection["id"] not in _collection_ids:
                    _collection_ids.add(collection["id"])
                    items_for_full_recognition.append(key)

        logger.info(f"发现 {len(items_for_full_recognition)} 个有价值的新条目。")

        if not items_for_full_recognition:
            return

        for mtype, tmdbid in items_for_full_recognition:
            mediainfo = self.chain.recognize_media(
                mtype=MediaType(mtype),
                media_source=MediaSource.TMDB,
                media_id=str(tmdbid),
            )
            if not mediainfo:
                continue

            if mediainfo.type == MediaType.MOVIE:
                self._handle_movie(mediainfo, collections)
            else:
                self._handle_tv_show(mediainfo)

    def _handle_movie(self, mediainfo: MediaInfo, collections: dict):
        """处理电影逻辑"""
        collection_id, collection_name = self._get_collection_id(mediainfo)
        if not collection_id:
            return

        if str(collection_id) not in collections:
            collections[str(collection_id)] = {
                "follow_up": True,
                "name": collection_name,
            }
            logger.info(
                f"{mediainfo.tmdb_id} {mediainfo.title_year} 添加至系列合集 {collection_id} {collection_name}"
            )

    def _handle_tv_show(self, mediainfo: MediaInfo):
        """处理电视剧逻辑"""
        next_episode = mediainfo.next_episode_to_air or {}
        if not (air_date := next_episode.get("air_date")):
            logger.info(
                f"{mediainfo.tmdb_id} {mediainfo.title_year} 没有新集或播出日期"
            )
            return

        season_number = next_episode.get("season_number", 1)
        episode_number = next_episode.get("episode_number", 1)

        _key = self.build_key(mediainfo.type.value, str(mediainfo.tmdb_id))
        marker = build_tv_marker(season_number, episode_number, air_date)
        if self.get_dismissed_markers().get(_key) == marker:
            logger.info(
                f"{mediainfo.title_year} S{season_number:02d}E{episode_number:02d} 已忽略本次提醒，等待后续新集/新季"
            )
            return

        season_number_str = f"S{season_number:02d}"
        episode_number_str = f"E{episode_number:02d}"

        msg_title = f"🆕 {mediainfo.title_year} {season_number_str}{episode_number_str} 即将播出"
        msg_text = (
            f"🎬 标题：{next_episode.get('name') or '暂无标题'}\n"
            f"📅 播出日期：{air_date[:10]}\n"
            f"👉 是否订阅该系列的最新作品？\n"
        )

        self._send_menu_message(
            mediainfo,
            msg_title,
            msg_text,
            meta_extra={
                "notice_title": msg_title,
                "episode_name": next_episode.get("name") or "",
                "air_date": air_date[:10],
                "season_number": season_number,
                "episode_number": episode_number,
                "marker": marker,
            },
        )

    def collection_follow_up(self, collections: dict[str, dict], ignore: set[tuple]):
        from app.chain.tmdb import TmdbChain

        tmdbchain = TmdbChain()

        logger.info(f"开始检查 {len(collections)} 个电影合集...")
        for collection_id, followinfo in collections.items():
            if not followinfo.get("follow_up"):
                continue

            collection_info = tmdbchain.tmdb_collection(
                collection_id=int(collection_id)
            )
            if not collection_info:
                continue

            latest_part = max(
                collection_info, key=lambda p: p.release_date or "0000-00-00"
            )
            media_type = latest_part.type
            tmdbid = latest_part.tmdb_id

            latest_release_date = followinfo.get("latest_release_date") or "0000-00-00"
            latest_air_date = followinfo.get("air_date")

            if (latest_part.release_date or "") > latest_release_date:
                followinfo["parts"] = [
                    self.build_key(p.type.value, str(p.tmdb_id))
                    for p in collection_info
                ]
                followinfo["latest_release_date"] = latest_part.release_date

            if not self._should_track_media(latest_part):
                followinfo["follow_up"] = False

            if latest_air_date and not self.is_date_in_range(
                latest_air_date, threshold_days=self.config.after_days
            ):
                logger.info(
                    f"{followinfo.get('name') or collection_id} 没有新的系列电影上映"
                )
                continue

            if (
                not followinfo["follow_up"]
                or (latest_part.type.value, str(latest_part.tmdb_id)) in ignore
            ):
                continue

            if media_type == MediaType.MOVIE:
                next_air_date, msg = self.find_earliest_date(tmdbid)
                followinfo["air_date"] = next_air_date
            else:
                next_air_date, msg = None, ""

            if next_air_date is None or not self.is_date_in_range(
                next_air_date, threshold_days=self.config.after_days
            ):
                logger.info(
                    f"{latest_part.title} 非院线发行日期: {next_air_date if next_air_date else '暂无'}，不符合提醒条件"
                )
                continue

            _key = self.build_key(latest_part.type.value, str(latest_part.tmdb_id))
            marker = build_movie_marker(latest_part.tmdb_id, next_air_date)
            if self.get_dismissed_markers().get(_key) == marker:
                logger.info(
                    f"{latest_part.title_year} 已忽略本次提醒，等待系列后续新作"
                )
                continue

            msg_title = f"🆕 {followinfo.get('name')} 有新的电影即将上线！"
            msg_text = (
                f"🎬 最新电影：{latest_part.title_year}\n"
                f"{msg}\n"
                f"📅 日期：{next_air_date[:10]}\n\n"
                f"👉 是否订阅该系列的最新作品？\n"
            )

            self._send_menu_message(
                latest_part,
                msg_title,
                msg_text,
                meta_extra={
                    "notice_title": msg_title,
                    "episode_name": msg,
                    "air_date": next_air_date[:10],
                    "collection_id": str(collection_id),
                    "collection_name": followinfo.get("name") or "",
                    "marker": marker,
                },
            )

    def _get_collection_id(self, mediainfo: MediaInfo) -> tuple[int | None, str | None]:
        """获取媒体的合集ID"""
        tmdb_info = mediainfo.tmdb_info or {}
        btc = tmdb_info.get("belongs_to_collection") or {}
        collection_id = btc.get("id")
        if not collection_id:
            logger.warn(
                f"{mediainfo.tmdb_id} {mediainfo.title_year} 未获取到所属合集ID, 等待下次检查"
            )
        return collection_id, btc.get("name")

    def _should_track_media(self, mediainfo: MediaInfo) -> bool:
        """判断是否在跟进时间范围内"""
        air_date = mediainfo.last_air_date or mediainfo.release_date
        if not air_date or not self.is_date_in_range(
            air_date, datetime.now(), 365 * self.config.threshold_years
        ):
            logger.info(
                f"{mediainfo.title_year} 已超过设定年限: {self.config.threshold_years} 年，不再跟进"
            )
            return False
        return True

    def find_earliest_date(self, tmdbid: int):
        results = TmdbApi().movie.release_dates(tmdbid) or []
        _release_date, iso_3166_1, note, _type = (
            "9999-12-31T23:59:59.999Z",
            "",
            "",
            4,
        )
        for result in results:
            for _d in result.get("release_dates", []):
                if (
                    _d.get("type", 0) > 3
                    and (_date := _d.get("release_date"))
                    and _date < _release_date
                ):
                    _release_date, iso_3166_1, note, _type = (
                        _date,
                        result.get("iso_3166_1"),
                        _d.get("note"),
                        _d.get("type"),
                    )
        return (
            _release_date if _release_date != "9999-12-31T23:59:59.999Z" else None,
            self.movie_release_info(iso_3166_1, note, _type),
        )

    def _need_follow_up(
        self, ignore: set[tuple[str, str]], collections: dict[str, dict]
    ) -> set[tuple[str, str]]:
        subscriptions = {
            (sub.type, sub.media_id)
            for sub in SubscribeOper().list()
            if normalize_media_source(sub.media_source) == MediaSource.TMDB
            and sub.media_id
        }
        notified_items = {
            _key for data in (self.get_data() or []) if (_key := self.parse_key(data.key))
        }

        dismissed_markers = self.get_dismissed_markers()
        dismissed_keys = {
            _key for k in dismissed_markers if (_key := self.parse_key(k))
        }
        already_subscribed_items = (
            ignore | notified_items | dismissed_keys
        ) & subscriptions
        if already_subscribed_items:
            logger.debug(f"清理 {len(already_subscribed_items)} 个已订阅的条目")
            markers_changed = False
            for item in already_subscribed_items:
                ignore.discard(item)
                key_str = self.build_key(*item)
                self._remove_pending_item(key_str)
                if key_str in dismissed_markers:
                    dismissed_markers.pop(key_str, None)
                    markers_changed = True
            self.save_ignore_keys(ignore)
            if markers_changed:
                self.save_dismissed_markers(dismissed_markers)

        ignore |= subscriptions | notified_items

        excluded_items = {
            _key
            for collection in collections.values()
            if (parts := collection.get("parts"))
            for k in parts
            if (_key := self.parse_key(k))
        }.union(ignore)

        serveritems = self.get_media_server_items(exclude=excluded_items) or set()
        subscribehis = (
            {
                (sub.type, sub.media_id)
                for sub in self.get_subscribe_history(exclude=excluded_items)
                if sub.media_source == MediaSource.TMDB and sub.media_id
            }
            if self.config.check_sub_history
            else set()
        )
        return serveritems.union(subscribehis)

    # =========================================================================
    # 通知发送与待处理队列管理
    # =========================================================================

    def _send_menu_message(
        self,
        mediainfo: MediaInfo,
        title: str,
        text: str,
        meta_extra: dict | None = None,
    ):
        """发送带有交互指引与内联按钮的续作通知"""
        _key = self.build_key(mediainfo.type.value, str(mediainfo.tmdb_id))
        seq = self._register_pending_key(_key)
        payload = self.clean_media_info(mediainfo, meta_extra=meta_extra, seq=seq)
        self.save_data(_key, payload)

        dismissed = self.get_dismissed_markers()
        if _key in dismissed:
            dismissed.pop(_key, None)
            self.save_dismissed_markers(dismissed)

        full_text = f"{text.rstrip()}\n\n{build_notification_hint(seq)}"
        buttons = build_inline_buttons(self.__class__.__name__, _key)
        self.post_message(
            title=title,
            text=full_text,
            mtype=MessageType.Plugin,
            buttons=buttons,
        )

    def _get_pending_index(self) -> dict[str, Any]:
        raw = self.get_data("pending_index")
        if isinstance(raw, dict) and isinstance(raw.get("items"), dict):
            return {
                "next_seq": int(raw.get("next_seq") or 1),
                "items": {str(k): str(v) for k, v in raw["items"].items()},
            }
        return {"next_seq": 1, "items": {}}

    def _save_pending_index(self, index: dict[str, Any]):
        items = index.get("items") or {}
        if not items:
            index = {"next_seq": 1, "items": {}}
        self.save_data("pending_index", index)

    def _register_pending_key(self, _key: str) -> int:
        index = self._get_pending_index()
        for seq_str, stored_key in index["items"].items():
            if stored_key == _key:
                return int(seq_str)
        seq = max(1, int(index.get("next_seq") or 1))
        while str(seq) in index["items"]:
            seq += 1
        index["items"][str(seq)] = _key
        index["next_seq"] = seq + 1
        self._save_pending_index(index)
        return seq

    def _remove_pending_item(self, _key: str):
        self.del_data(_key)
        index = self._get_pending_index()
        changed = False
        for seq_str in [s for s, k in index["items"].items() if k == _key]:
            index["items"].pop(seq_str, None)
            changed = True
        if changed:
            self._save_pending_index(index)

    def list_pending_items(self) -> list[tuple[int, str, dict[str, Any]]]:
        """同步并返回所有有效的待处理项 [(seq, key, data), ...]。"""
        index = self._get_pending_index()
        items_map: dict[str, str] = dict(index["items"])
        changed = False

        all_rows = self.get_data() or []
        valid_data_by_key: dict[str, dict[str, Any]] = {}
        for row in all_rows:
            if self.parse_key(row.key) and isinstance(row.value, dict):
                valid_data_by_key[row.key] = row.value

        for seq_str in list(items_map.keys()):
            if items_map[seq_str] not in valid_data_by_key:
                items_map.pop(seq_str, None)
                changed = True

        indexed_keys = set(items_map.values())
        next_seq = max(1, int(index.get("next_seq") or 1))
        for _key in sorted(valid_data_by_key.keys()):
            if _key not in indexed_keys:
                while str(next_seq) in items_map:
                    next_seq += 1
                items_map[str(next_seq)] = _key
                next_seq += 1
                changed = True

        if changed:
            self._save_pending_index({"next_seq": next_seq, "items": items_map})

        result: list[tuple[int, str, dict[str, Any]]] = []
        for seq_str, _key in sorted(items_map.items(), key=lambda kv: int(kv[0])):
            if _key in valid_data_by_key:
                result.append((int(seq_str), _key, valid_data_by_key[_key]))
        return result

    def _resolve_pending_by_seq(
        self, seq: int
    ) -> tuple[str | None, dict[str, Any] | None]:
        for item_seq, _key, data in self.list_pending_items():
            if item_seq == seq:
                return _key, data
        return None, None

    def _resolve_seq_by_key(self, _key: str) -> int | None:
        for item_seq, key, _ in self.list_pending_items():
            if key == _key:
                return item_seq
        return None

    # =========================================================================
    # 核心动作：一键订阅 / 自选配置 / 忽略本次 / 不再追踪
    # =========================================================================

    @staticmethod
    def _normalize_subscription_payload(data: dict) -> dict:
        """将插件存量 TMDB 身份字段投影为 V3 媒体身份合同，并剥离内部元数据。"""
        payload = dict(data)
        payload.pop("_meta", None)
        legacy_tmdb_id = payload.pop("tmdbid", None)
        payload.pop("doubanid", None)
        payload.pop("bangumiid", None)

        media_source = normalize_media_source(payload.get("media_source"))
        media_id = str(payload.get("media_id") or "").strip()
        if not media_source and legacy_tmdb_id:
            media_source = MediaSource.TMDB
            media_id = str(legacy_tmdb_id).strip()

        if media_source and media_id and media_id != "0":
            payload["media_source"] = media_source
            payload["media_id"] = media_id
        else:
            payload.pop("media_source", None)
            payload.pop("media_id", None)
        return payload

    def _build_subscribe_kwargs(
        self,
        data: dict[str, Any],
        overrides: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        overrides = overrides or {}
        base = self._normalize_subscription_payload(data)
        mtype_raw = base.pop("mtype", None)
        if not mtype_raw:
            mtype_raw = (
                MediaType.TV.value
                if base.get("season") is not None
                else MediaType.MOVIE.value
            )
        mtype_enum = MediaType(mtype_raw) if isinstance(mtype_raw, str) else mtype_raw
        is_tv = mtype_enum == MediaType.TV

        add_kwargs: dict[str, Any] = {
            **base,
            "mtype": mtype_enum,
        }
        applied: dict[str, Any] = {}

        if is_tv:
            season = (
                overrides.get("season")
                if overrides.get("season") is not None
                else base.get("season")
            )
            start_ep = (
                overrides.get("start_episode")
                if overrides.get("start_episode") is not None
                else base.get("start_episode", 0)
            )
            add_kwargs["season"] = int(season) if season is not None else 1
            add_kwargs["start_episode"] = int(start_ep or 0)
            applied["season"] = add_kwargs["season"]
            applied["start_episode"] = add_kwargs["start_episode"]
        else:
            add_kwargs["season"] = None
            add_kwargs.pop("start_episode", None)

        for field_name in ("quality", "resolution", "save_path"):
            val = overrides.get(field_name)
            if val:
                add_kwargs[field_name] = val
                applied[field_name] = val

        if overrides.get("best_version") is not None:
            add_kwargs["best_version"] = int(overrides["best_version"])
            applied["best_version"] = add_kwargs["best_version"]
            if is_tv and overrides.get("best_version_full") is not None:
                add_kwargs["best_version_full"] = int(overrides["best_version_full"])
                applied["best_version_full"] = add_kwargs["best_version_full"]

        if overrides.get("filter_groups"):
            add_kwargs["filter_groups"] = list(overrides["filter_groups"])
            applied["filter_groups"] = add_kwargs["filter_groups"]

        return add_kwargs, applied

    def _execute_subscribe(
        self,
        _key: str,
        channel=None,
        source=None,
        userid=None,
        username=None,
        overrides: dict[str, Any] | None = None,
        original_message_id=None,
        original_chat_id=None,
    ) -> tuple[bool, str, str]:
        data = self.get_data(_key) or {}
        if not data:
            return (
                False,
                "添加订阅失败",
                "该续作信息已处理或已过时，请发送 /fu 查看最新待处理列表。",
            )

        add_kwargs, applied = self._build_subscribe_kwargs(data, overrides=overrides)
        try:
            sid, msg = SubscribeChain().add(
                **add_kwargs,
                channel=channel,
                source=source,
                userid=userid,
                username=username or self.plugin_name,
                message=False,
            )
        except Exception as e:
            logger.error(f"调用 SubscribeChain.add 失败 ({_key}): {e!s}")
            return False, "添加订阅失败", f"原因：{e!s}"

        if sid:
            self._remove_pending_item(_key)
            dismissed = self.get_dismissed_markers()
            if _key in dismissed:
                dismissed.pop(_key, None)
                self.save_dismissed_markers(dismissed)
            if original_message_id and original_chat_id:
                try:
                    self.chain.delete_message(
                        channel, source, original_message_id, original_chat_id
                    )
                except Exception:
                    pass
            receipt_title, receipt_text = format_subscribe_receipt(data, applied)
            return True, receipt_title, receipt_text

        return False, "添加订阅失败", f"原因：{msg or '未知错误'}"

    def _execute_skip(self, _key: str) -> tuple[str, str]:
        data = self.get_data(_key) or {}
        meta = data.get("_meta") or {}
        marker = meta.get("marker")
        if not marker:
            mtype = data.get("mtype") or (_key.split(".", 1)[0] if "." in _key else "")
            if mtype == MediaType.TV.value:
                marker = build_tv_marker(
                    meta.get("season_number") or data.get("season"),
                    meta.get("episode_number"),
                    meta.get("air_date"),
                )
            else:
                marker = build_movie_marker(
                    data.get("media_id") or data.get("tmdbid") or _key,
                    meta.get("air_date"),
                )

        dismissed = self.get_dismissed_markers()
        dismissed[_key] = marker
        self.save_dismissed_markers(dismissed)
        self._remove_pending_item(_key)

        if data:
            title_year = f"{data.get('title', '')} ({data.get('year', '')})".replace(
                " ()", ""
            )
            ep_tag = ""
            if meta.get("season_number") and meta.get("episode_number"):
                ep_tag = f" S{int(meta['season_number']):02d}E{int(meta['episode_number']):02d}"
            return (
                f"⏭️ 已忽略本次提醒：{title_year}{ep_tag}",
                "该系列仍保留追踪，后续有新集、新一季或系列新作时会再次提醒。",
            )
        return f"⏭️ 已忽略本次提醒：{_key}", "后续出现新续作时仍会提醒。"

    def _execute_mute(self, _key: str) -> tuple[str, str]:
        data = self.get_data(_key) or {}
        meta = data.get("_meta") or {}
        self._remove_pending_item(_key)
        self.update_ignore_keys(_key)

        dismissed = self.get_dismissed_markers()
        if _key in dismissed:
            dismissed.pop(_key, None)
            self.save_dismissed_markers(dismissed)

        collections = self.get_collections()
        collection_id = meta.get("collection_id")
        collection_muted = False
        if collection_id and str(collection_id) in collections:
            collections[str(collection_id)]["follow_up"] = False
            collection_muted = True
        else:
            for _, info in collections.items():
                parts = info.get("parts") or []
                if _key in parts:
                    info["follow_up"] = False
                    collection_muted = True
        if collection_muted:
            self.save_collections(collections)

        if data:
            title_year = f"{data.get('title', '')} ({data.get('year', '')})".replace(
                " ()", ""
            )
            series_hint = (
                f"系列「{meta.get('collection_name')}」"
                if meta.get("collection_name")
                else f"「{title_year}」"
            )
            return (
                f"🚫 已停止追踪：{title_year}",
                f"已将 {series_hint} 移出跟进名单，后续不再提醒。",
            )
        return f"🚫 已停止追踪：{_key}", "后续将不再提醒该系列。"

    def _handle_add(
        self, channel, source, userid, original_message_id, original_chat_id, _key: str
    ):
        ok, title, text = self._execute_subscribe(
            _key=_key,
            channel=channel,
            source=source,
            userid=userid,
            original_message_id=original_message_id,
            original_chat_id=original_chat_id,
        )
        buttons = None
        if not ok and self.get_data(_key):
            buttons = build_inline_buttons(self.__class__.__name__, _key)
        self.post_message(
            channel=channel,
            source=source,
            title=title,
            text=text,
            userid=userid,
            buttons=buttons,
            original_message_id=original_message_id if not ok else None,
            original_chat_id=original_chat_id if not ok else None,
        )

    def _handle_skip(
        self, channel, source, userid, original_message_id, original_chat_id, _key: str
    ):
        title, text = self._execute_skip(_key)
        self.post_message(
            channel=channel,
            source=source,
            title=title,
            text=text,
            userid=userid,
            original_message_id=original_message_id,
            original_chat_id=original_chat_id,
        )

    def _handle_mute(
        self, channel, source, userid, original_message_id, original_chat_id, _key: str
    ):
        title, text = self._execute_mute(_key)
        self.post_message(
            channel=channel,
            source=source,
            title=title,
            text=text,
            userid=userid,
            original_message_id=original_message_id,
            original_chat_id=original_chat_id,
        )

    # =========================================================================
    # 微信 / 企业微信文本指令与多步配置向导
    # =========================================================================

    def _handle_followup_command(
        self,
        arg_str: str,
        channel=None,
        source=None,
        userid=None,
        username=None,
        chat_id=None,
    ):
        action, seq = parse_followup_command(arg_str)

        if action == "help":
            self.post_message(
                channel=channel,
                source=source,
                title="📖 续作跟进指令帮助",
                text=render_help_text(),
                userid=userid,
            )
            return

        if action == "scan":
            self._clear_user_session(userid)
            self._run_scan_command(channel=channel, source=source, userid=userid)
            return

        if action == "list":
            self._show_pending_list(
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                chat_id=chat_id,
                page=0,
            )
            return

        if action == "invalid" or seq is None:
            self.post_message(
                channel=channel,
                source=source,
                title="❓ 未识别的续作指令",
                text=f"收到：{arg_str}\n\n{render_help_text()}",
                userid=userid,
            )
            return

        _key, data = self._resolve_pending_by_seq(seq)
        if not _key or not data:
            self.post_message(
                channel=channel,
                source=source,
                title=f"未找到编号 #{seq}",
                text="该条目可能已订阅、已忽略或编号已更新。\n发送 /fu 可查看当前待处理列表。",
                userid=userid,
            )
            return

        if action == "add":
            self._clear_user_session(userid)
            _, title, text = self._execute_subscribe(
                _key=_key,
                channel=channel,
                source=source,
                userid=userid,
                username=username,
            )
            self.post_message(
                channel=channel, source=source, title=title, text=text, userid=userid
            )
        elif action == "cfg":
            self._enter_config_mode_by_key(
                _key=_key,
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                chat_id=chat_id,
                seq=seq,
            )
        elif action == "skip":
            self._clear_user_session(userid)
            title, text = self._execute_skip(_key)
            self.post_message(
                channel=channel, source=source, title=title, text=text, userid=userid
            )
        elif action == "mute":
            self._clear_user_session(userid)
            title, text = self._execute_mute(_key)
            self.post_message(
                channel=channel, source=source, title=title, text=text, userid=userid
            )

    def _show_pending_list(
        self,
        channel=None,
        source=None,
        userid=None,
        username=None,
        chat_id=None,
        page: int = 0,
    ):
        items = self.list_pending_items()
        title, text, actual_page, _ = render_pending_list(
            items, page=page, session_active=bool(items)
        )
        if items and userid not in (None, ""):
            session = InteractiveSession(
                user_id=str(userid),
                channel=channel,
                source=source,
                username=username,
                chat_id=str(chat_id) if chat_id not in (None, "") else None,
                mode="list",
                page=actual_page,
            )
            self._set_user_session(session)
        else:
            self._clear_user_session(userid)

        self.post_message(
            channel=channel,
            source=source,
            title=title,
            text=text,
            userid=userid,
        )

    def _enter_config_mode_by_key(
        self,
        _key: str,
        channel=None,
        source=None,
        userid=None,
        username=None,
        chat_id=None,
        seq: int | None = None,
    ):
        data = self.get_data(_key) or {}
        if not data:
            self.post_message(
                channel=channel,
                source=source,
                title="条目已失效",
                text="该续作信息已处理或已过时，请发送 /fu 查看最新待处理列表。",
                userid=userid,
            )
            return

        if seq is None:
            seq = self._resolve_seq_by_key(_key) or self._register_pending_key(_key)

        mtype_str = data.get("mtype") or (
            MediaType.TV.value if data.get("season") is not None else MediaType.MOVIE.value
        )
        is_tv = mtype_str == MediaType.TV.value
        meta = data.get("_meta") or {}

        season_options = list(meta.get("available_seasons") or [])
        media_id = str(data.get("media_id") or data.get("tmdbid") or "").strip()
        if is_tv and not season_options and media_id:
            season_options = self._fetch_available_seasons(media_id)

        draft: dict[str, Any] = {
            "quality": None,
            "resolution": None,
            "best_version": None,
            "best_version_full": None,
            "filter_groups": [],
            "save_path": None,
        }
        if is_tv:
            draft["season"] = data.get("season") or meta.get("season_number") or 1
            draft["start_episode"] = int(data.get("start_episode") or 0)

        session = InteractiveSession(
            user_id=str(userid),
            channel=channel,
            source=source,
            username=username,
            chat_id=str(chat_id) if chat_id not in (None, "") else None,
            mode="config_menu",
            target_key=_key,
            target_seq=seq,
            draft=draft,
            season_options=season_options,
        )
        self._set_user_session(session)

        title, text = render_config_menu(
            seq=seq,
            data=data,
            draft=draft,
            season_options=season_options,
        )
        self.post_message(
            channel=channel,
            source=source,
            title=title,
            text=text,
            userid=userid,
        )

    def _handle_session_input(
        self,
        text: str,
        channel=None,
        source=None,
        userid=None,
        username=None,
        chat_id=None,
    ):
        raw = (text or "").strip()
        if not raw:
            return

        if raw.startswith("/"):
            parts = raw.split()
            cmd = parts[0]
            rest = " ".join(parts[1:])
            if cmd in {"/fu", "/follow_up"}:
                if cmd == "/follow_up" and not rest:
                    self._clear_user_session(userid)
                    self._run_scan_command(channel=channel, source=source, userid=userid)
                else:
                    self._handle_followup_command(
                        arg_str=rest,
                        channel=channel,
                        source=source,
                        userid=userid,
                        username=username,
                        chat_id=chat_id,
                    )
                return

            self._clear_user_session(userid)
            eventmanager.send_event(
                EventType.CommandExcute,
                {
                    "cmd": raw,
                    "user": userid,
                    "channel": channel,
                    "source": source,
                },
            )
            return

        session = self._get_active_session(userid)
        if not session:
            return

        session.channel = channel or session.channel
        session.source = source or session.source
        session.username = username or session.username
        if chat_id not in (None, ""):
            session.chat_id = str(chat_id)
        session.touch()

        lowered = raw.lower()
        if lowered in CANCEL_WORDS:
            self._clear_user_session(userid)
            self.post_message(
                channel=session.channel,
                source=session.source,
                title="已退出续作交互",
                userid=userid,
            )
            return

        if session.mode == "list":
            self._handle_list_mode_input(session, raw)
        elif session.mode == "config_menu":
            self._handle_config_menu_input(session, raw)
        elif session.mode == "edit_season":
            self._handle_edit_season_input(session, raw)
        elif session.mode == "edit_start_ep":
            self._handle_edit_start_ep_input(session, raw)
        elif session.mode == "edit_quality":
            self._handle_edit_quality_input(session, raw)
        elif session.mode == "edit_best_version":
            self._handle_edit_best_version_input(session, raw)
        elif session.mode == "edit_filter_groups":
            self._handle_edit_filter_groups_input(session, raw)
        elif session.mode == "edit_save_path":
            self._handle_edit_save_path_input(session, raw)

    def _handle_list_mode_input(self, session: InteractiveSession, raw: str):
        lowered = raw.lower()
        if lowered in {"p", "prev", "上一页"}:
            self._show_pending_list(
                channel=session.channel,
                source=session.source,
                userid=session.user_id,
                username=session.username,
                chat_id=session.chat_id,
                page=max(0, session.page - 1),
            )
            return
        if lowered in {"n", "next", "下一页"}:
            self._show_pending_list(
                channel=session.channel,
                source=session.source,
                userid=session.user_id,
                username=session.username,
                chat_id=session.chat_id,
                page=session.page + 1,
            )
            return
        if lowered in {"刷新", "列表", "list", "refresh"}:
            self._show_pending_list(
                channel=session.channel,
                source=session.source,
                userid=session.user_id,
                username=session.username,
                chat_id=session.chat_id,
                page=session.page,
            )
            return

        triggered, stripped = parse_plain_text_trigger(raw)
        cmd_arg = stripped if triggered else raw
        action, _ = parse_followup_command(cmd_arg)

        if action == "invalid":
            self._arm_input_session(session)
            self.post_message(
                channel=session.channel,
                source=session.source,
                title="输入未识别",
                text="请直接回复编号（如 1）、选 1、略 1、停 1、上一页/下一页，或回复「退出」结束交互。",
                userid=session.user_id,
            )
            return

        self._handle_followup_command(
            arg_str=cmd_arg,
            channel=session.channel,
            source=session.source,
            userid=session.user_id,
            username=session.username,
            chat_id=session.chat_id,
        )

    def _send_config_menu(self, session: InteractiveSession, notice_prefix: str = ""):
        data = self.get_data(session.target_key) if session.target_key else None
        if not data:
            self._clear_user_session(session.user_id)
            self.post_message(
                channel=session.channel,
                source=session.source,
                title="条目已失效",
                text="该续作条目已被处理，交互已结束。",
                userid=session.user_id,
            )
            return

        session.mode = "config_menu"
        self._set_user_session(session)
        title, text = render_config_menu(
            seq=session.target_seq or 1,
            data=data,
            draft=session.draft,
            season_options=session.season_options,
        )
        if notice_prefix:
            text = f"{notice_prefix}\n{text}"
        self.post_message(
            channel=session.channel,
            source=session.source,
            title=title,
            text=text,
            userid=session.user_id,
        )

    def _handle_config_menu_input(self, session: InteractiveSession, raw: str):
        lowered = raw.lower()
        data = self.get_data(session.target_key) if session.target_key else None
        if not data:
            self._clear_user_session(session.user_id)
            self.post_message(
                channel=session.channel,
                source=session.source,
                title="条目已失效",
                text="该续作条目已被处理，请发送 /fu 查看最新待处理列表。",
                userid=session.user_id,
            )
            return

        if lowered in BACK_WORDS or lowered in {"列表", "list"}:
            self._show_pending_list(
                channel=session.channel,
                source=session.source,
                userid=session.user_id,
                username=session.username,
                chat_id=session.chat_id,
                page=0,
            )
            return

        if lowered in {"略", "忽略", "跳过", "忽略本次", "skip"}:
            self._clear_user_session(session.user_id)
            title, text = self._execute_skip(session.target_key)
            self.post_message(
                channel=session.channel,
                source=session.source,
                title=title,
                text=text,
                userid=session.user_id,
            )
            return

        if lowered in {"停", "停止", "不再追踪", "不再提醒", "屏蔽", "mute"}:
            self._clear_user_session(session.user_id)
            title, text = self._execute_mute(session.target_key)
            self.post_message(
                channel=session.channel,
                source=session.source,
                title=title,
                text=text,
                userid=session.user_id,
            )
            return

        if lowered in CONFIRM_WORDS:
            ok, title, text = self._execute_subscribe(
                _key=session.target_key,
                channel=session.channel,
                source=session.source,
                userid=session.user_id,
                username=session.username,
                overrides=session.draft,
            )
            if ok:
                self._clear_user_session(session.user_id)
            else:
                self._arm_input_session(session)
                text = f"{text}\n\n可继续修改配置后回复 0 重试，或回复「取消」退出。"
            self.post_message(
                channel=session.channel,
                source=session.source,
                title=title,
                text=text,
                userid=session.user_id,
            )
            return

        mtype_str = data.get("mtype") or (
            MediaType.TV.value if data.get("season") is not None else MediaType.MOVIE.value
        )
        is_tv = mtype_str == MediaType.TV.value

        if is_tv:
            step_map = {
                "1": "edit_season",
                "2": "edit_start_ep",
                "3": "edit_quality",
                "4": "edit_best_version",
                "5": "edit_filter_groups",
                "6": "edit_save_path",
            }
        else:
            step_map = {
                "1": "edit_quality",
                "2": "edit_best_version",
                "3": "edit_filter_groups",
                "4": "edit_save_path",
            }

        next_mode = step_map.get(raw)
        if not next_mode:
            self._arm_input_session(session)
            max_idx = 6 if is_tv else 4
            self.post_message(
                channel=session.channel,
                source=session.source,
                title="请输入有效选项",
                text=f"请回复 1~{max_idx} 修改配置，回复 0 或「确认」提交订阅，回复「返回」回列表，或回复「取消」退出。",
                userid=session.user_id,
            )
            return

        session.mode = next_mode
        if next_mode == "edit_season":
            title, text = render_season_prompt(
                session.season_options, session.draft.get("season")
            )
        elif next_mode == "edit_start_ep":
            suggested = int(data.get("start_episode") or 0)
            title, text = render_start_episode_prompt(
                int(session.draft.get("start_episode") or 0), suggested
            )
        elif next_mode == "edit_quality":
            title, text = render_quality_prompt(
                session.draft.get("quality"), session.draft.get("resolution")
            )
        elif next_mode == "edit_best_version":
            title, text = render_best_version_prompt(
                is_tv=is_tv,
                best_version=session.draft.get("best_version"),
                best_version_full=session.draft.get("best_version_full"),
            )
        elif next_mode == "edit_filter_groups":
            session.rule_group_options = self._get_user_filter_rule_groups()
            title, text = render_filter_groups_prompt(
                session.rule_group_options, session.draft.get("filter_groups")
            )
        else:
            session.save_path_options = self._get_download_dir_options(mtype_str)
            title, text = render_save_path_prompt(
                session.save_path_options, session.draft.get("save_path")
            )

        self._set_user_session(session)
        self.post_message(
            channel=session.channel,
            source=session.source,
            title=title,
            text=text,
            userid=session.user_id,
        )

    def _handle_edit_season_input(self, session: InteractiveSession, raw: str):
        if raw.lower() in BACK_WORDS:
            self._send_config_menu(session)
            return
        m = re.fullmatch(r"s?(\d+)", raw, re.IGNORECASE)
        if not m or int(m.group(1)) < 1:
            self._arm_input_session(session)
            self.post_message(
                channel=session.channel,
                source=session.source,
                title="季号格式有误",
                text="请回复正整数季号（如 1、2），或回复「返回」。",
                userid=session.user_id,
            )
            return

        new_season = int(m.group(1))
        session.draft["season"] = new_season
        data = self.get_data(session.target_key) or {}
        media_id = str(data.get("media_id") or data.get("tmdbid") or "").strip()
        if media_id:
            history = self.get_subscribe_history(tmdbid=media_id, type=MediaType.TV)
            total_ep = next(
                (item.total_episode for item in history if item.season == new_season), 0
            )
            session.draft["start_episode"] = total_ep + 1 if total_ep else 0

        self._send_config_menu(session, notice_prefix=f"✔️ 已将订阅季数设为：第 {new_season} 季")

    def _handle_edit_start_ep_input(self, session: InteractiveSession, raw: str):
        if raw.lower() in BACK_WORDS:
            self._send_config_menu(session)
            return
        if not raw.isdigit():
            self._arm_input_session(session)
            self.post_message(
                channel=session.channel,
                source=session.source,
                title="起始集格式有误",
                text="请回复非负整数（0 表示整季），或回复「返回」。",
                userid=session.user_id,
            )
            return
        start_ep = int(raw)
        session.draft["start_episode"] = start_ep
        desc = f"第 {start_ep} 集起" if start_ep > 0 else "整季（不限起始集）"
        self._send_config_menu(session, notice_prefix=f"✔️ 已将起始集数设为：{desc}")

    def _handle_edit_quality_input(self, session: InteractiveSession, raw: str):
        if raw.lower() in BACK_WORDS:
            self._send_config_menu(session)
            return
        res_val, qual_val, matched = parse_custom_quality_input(raw)
        if not matched:
            self._arm_input_session(session)
            self.post_message(
                channel=session.channel,
                source=session.source,
                title="质量/分辨率输入未识别",
                text="请回复编号 0~10，或输入如「4k web-dl」「分辨率=1080p 质量=Remux」，或回复「返回」。",
                userid=session.user_id,
            )
            return

        if res_val is not None:
            session.draft["resolution"] = res_val or None
        if qual_val is not None:
            session.draft["quality"] = qual_val or None
        self._send_config_menu(session, notice_prefix="✔️ 已更新质量/分辨率设置")

    def _handle_edit_best_version_input(self, session: InteractiveSession, raw: str):
        if raw.lower() in BACK_WORDS:
            self._send_config_menu(session)
            return
        data = self.get_data(session.target_key) or {}
        is_tv = (data.get("mtype") or MediaType.TV.value) == MediaType.TV.value

        if raw == "0":
            session.draft["best_version"] = None
            session.draft["best_version_full"] = None
            notice = "✔️ 洗版模式已恢复默认"
        elif raw == "1" or raw in {"关", "关闭", "off"}:
            session.draft["best_version"] = 0
            session.draft["best_version_full"] = 0
            notice = "✔️ 洗版模式已设为：关闭"
        elif raw == "2" or raw in {"开", "开启", "分集", "on"}:
            session.draft["best_version"] = 1
            session.draft["best_version_full"] = 0
            notice = "✔️ 洗版模式已设为：开启（分集洗版）" if is_tv else "✔️ 洗版模式已设为：开启"
        elif is_tv and (raw == "3" or raw in {"全集", "全集洗版"}):
            session.draft["best_version"] = 1
            session.draft["best_version_full"] = 1
            notice = "✔️ 洗版模式已设为：开启（全集洗版）"
        else:
            self._arm_input_session(session)
            max_choice = 3 if is_tv else 2
            self.post_message(
                channel=session.channel,
                source=session.source,
                title="请输入有效编号",
                text=f"请回复 0~{max_choice}，或回复「返回」。",
                userid=session.user_id,
            )
            return

        self._send_config_menu(session, notice_prefix=notice)

    def _handle_edit_filter_groups_input(self, session: InteractiveSession, raw: str):
        if raw.lower() in BACK_WORDS:
            self._send_config_menu(session)
            return
        if raw in {"0", "默认", "恢复默认", "清除"}:
            session.draft["filter_groups"] = []
            self._send_config_menu(session, notice_prefix="✔️ 过滤规则组已恢复默认")
            return

        tokens = [t.strip() for t in re.split(r"[,，\s]+", raw) if t.strip()]
        selected: list[str] = []
        options = session.rule_group_options or []
        for token in tokens:
            if token.isdigit():
                idx = int(token)
                if 1 <= idx <= len(options):
                    name = options[idx - 1]
                    if name not in selected:
                        selected.append(name)
                else:
                    self._arm_input_session(session)
                    self.post_message(
                        channel=session.channel,
                        source=session.source,
                        title=f"编号 {idx} 超出范围",
                        text=f"请回复 0 或 1~{len(options)}（多选用逗号分隔），或回复「返回」。",
                        userid=session.user_id,
                    )
                    return
            else:
                if token not in selected:
                    selected.append(token)

        session.draft["filter_groups"] = selected
        self._send_config_menu(
            session, notice_prefix=f"✔️ 已设置过滤规则组：{'、'.join(selected)}"
        )

    def _handle_edit_save_path_input(self, session: InteractiveSession, raw: str):
        if raw.lower() in BACK_WORDS:
            self._send_config_menu(session)
            return
        if raw in {"0", "默认", "恢复默认", "清除"}:
            session.draft["save_path"] = None
            self._send_config_menu(session, notice_prefix="✔️ 保存路径已恢复默认")
            return

        options = session.save_path_options or []
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= len(options):
                chosen = options[idx - 1]["path"]
                session.draft["save_path"] = chosen
                self._send_config_menu(session, notice_prefix=f"✔️ 保存路径已设为：{chosen}")
                return
            self._arm_input_session(session)
            self.post_message(
                channel=session.channel,
                source=session.source,
                title=f"目录编号 {idx} 超出范围",
                text="请回复有效编号，或直接输入完整保存路径（如 /downloads/tv），或回复「返回」。",
                userid=session.user_id,
            )
            return

        session.draft["save_path"] = raw
        self._send_config_menu(session, notice_prefix=f"✔️ 保存路径已设为：{raw}")

    # =========================================================================
    # 会话生命周期管理
    # =========================================================================

    def _session_timeout_seconds(self) -> int:
        if self.config and self.config.session_timeout:
            return int(self.config.session_timeout)
        return 300

    def _set_user_session(self, session: InteractiveSession):
        self._ensure_session_store()
        session.touch()
        with self._session_lock:
            self._sessions[session.user_id] = session
        self._arm_input_session(session)

    def _get_active_session(self, userid: Any) -> InteractiveSession | None:
        if userid is None or userid == "":
            return None
        self._ensure_session_store()
        key = str(userid)
        with self._session_lock:
            session = self._sessions.get(key)
            if not session:
                return None
            if session.is_expired(self._session_timeout_seconds()):
                self._sessions.pop(key, None)
                return None
            return session

    def _clear_user_session(self, userid: Any, disarm: bool = True):
        if userid is None or userid == "":
            return
        self._ensure_session_store()
        key = str(userid)
        with self._session_lock:
            session = self._sessions.pop(key, None)
        if disarm and session:
            self._disarm_input_session(session)

    def _arm_input_session(self, session: InteractiveSession):
        if plugin_input_interaction_manager is None:
            return
        try:
            plugin_input_interaction_manager.create_or_replace(
                user_id=session.user_id,
                plugin_id=self.__class__.__name__,
                channel=session.channel,
                source=session.source,
                username=session.username,
                chat_id=session.chat_id,
                prompt_id=f"followup:{session.mode}",
                timeout_seconds=self._session_timeout_seconds(),
                payload={"mode": session.mode, "target_key": session.target_key},
            )
        except Exception as e:
            logger.debug(f"注册插件输入会话失败（将回退至指令模式）: {e}")

    def _disarm_input_session(self, session: InteractiveSession):
        if plugin_input_interaction_manager is None:
            return
        try:
            plugin_input_interaction_manager.pop_by_user(
                user_id=session.user_id,
                channel=session.channel,
                source=session.source,
                chat_id=session.chat_id,
            )
        except Exception as e:
            logger.debug(f"释放插件输入会话失败: {e}")

    # =========================================================================
    # 动态选项读取（TMDB 季列表 / 过滤规则组 / 下载目录）
    # =========================================================================

    def _fetch_available_seasons(self, media_id: str) -> list[dict[str, Any]]:
        try:
            mediainfo = self.chain.recognize_media(
                mtype=MediaType.TV,
                media_source=MediaSource.TMDB,
                media_id=str(media_id),
            )
            return self._extract_available_seasons(mediainfo)
        except Exception as e:
            logger.debug(f"获取剧集季列表失败 (media_id={media_id}): {e}")
            return []

    @staticmethod
    def _extract_available_seasons(mediainfo: MediaInfo | None) -> list[dict[str, Any]]:
        if not mediainfo:
            return []
        seasons_out: list[dict[str, Any]] = []
        season_info = getattr(mediainfo, "season_info", None) or []
        if season_info:
            for item in season_info:
                if not isinstance(item, dict):
                    continue
                snum = item.get("season_number")
                if snum is None or int(snum) <= 0:
                    continue
                seasons_out.append(
                    {
                        "season": int(snum),
                        "episode_count": int(item.get("episode_count") or 0),
                        "name": item.get("name") or f"第 {int(snum)} 季",
                    }
                )
        elif getattr(mediainfo, "seasons", None):
            for snum, eps in sorted(mediainfo.seasons.items()):
                if int(snum) <= 0:
                    continue
                seasons_out.append(
                    {
                        "season": int(snum),
                        "episode_count": len(eps) if isinstance(eps, (list, tuple, set)) else 0,
                        "name": f"第 {int(snum)} 季",
                    }
                )
        seasons_out.sort(key=lambda x: x["season"])
        return seasons_out

    @staticmethod
    def _get_user_filter_rule_groups() -> list[str]:
        try:
            from app.schemas.types import SystemConfigKey

            try:
                from app.db.oper.systemconfig import SystemConfigOper
            except Exception:
                from app.db.systemconfig_oper import SystemConfigOper

            groups = SystemConfigOper().get(SystemConfigKey.UserFilterRuleGroups) or []
            names: list[str] = []
            for g in groups:
                name = g.get("name") if isinstance(g, dict) else getattr(g, "name", None)
                if name and name not in names:
                    names.append(str(name))
            return names
        except Exception as e:
            logger.debug(f"获取用户优先级规则组失败: {e}")
            return []

    @staticmethod
    def _get_download_dir_options(mtype_str: str) -> list[dict[str, str]]:
        try:
            try:
                from app.application.directory import DirectoryHelper
            except Exception:
                from app.helper.directory import DirectoryHelper

            dirs = DirectoryHelper().get_download_dirs() or []
            options: list[dict[str, str]] = []
            seen_paths = set()
            for d in dirs:
                path = getattr(d, "download_path", None)
                if not path or path in seen_paths:
                    continue
                dir_mtype = getattr(d, "media_type", None)
                if dir_mtype and dir_mtype != mtype_str:
                    continue
                seen_paths.add(path)
                name = getattr(d, "name", None) or ""
                storage = getattr(d, "storage", None) or ""
                label = (
                    name
                    or (f"{storage}: {path}" if storage and storage != "local" else path)
                )
                options.append({"label": label, "path": path})
            return options
        except Exception as e:
            logger.debug(f"获取下载目录列表失败: {e}")
            return []

    # =========================================================================
    # 数据持久化与媒体信息工具
    # =========================================================================

    def get_media_server_items(
        self, exclude: set[tuple[str, str]] = set()
    ) -> set[tuple[str, str]]:
        mediaservers = ServiceConfigHelper.get_mediaserver_configs()
        if not mediaservers:
            return set()
        items = set()
        serverchain = MediaServerChain()
        for mediaserver in mediaservers:
            if not mediaserver or not mediaserver.enabled:
                continue
            server_name = mediaserver.name
            libraries = serverchain.librarys(server_name)
            if not libraries:
                continue
            for library in libraries:
                if library.id not in self.config.libraries:
                    continue
                logger.info(f"正在获取 {server_name} 媒体库 {library.name} ...")

                for item in serverchain.items(
                    server=server_name, library_id=library.id
                ):
                    if (
                        not item
                        or item.media_source != MediaSource.TMDB
                        or not item.media_id
                    ):
                        continue
                    item_type = (
                        "电视剧" if item.item_type in ["Series", "show"] else "电影"
                    )
                    if (_key := (item_type, item.media_id)) not in exclude:
                        items.add(_key)
        return items

    def clean_media_info(
        self,
        mediainfo: MediaInfo,
        meta_extra: dict | None = None,
        seq: int | None = None,
    ) -> dict:
        """清洗 mediainfo 对象，保留订阅字段及交互所需的元数据。"""
        if not mediainfo:
            return {}

        meta_extra = dict(meta_extra or {})
        is_tv = mediainfo.type == MediaType.TV

        if is_tv:
            season = (
                meta_extra.get("season_number")
                or mediainfo.number_of_seasons
                or 1
            )
            history = self.get_subscribe_history(
                tmdbid=str(mediainfo.tmdb_id), type=mediainfo.type
            )
            total_episode = next(
                (item.total_episode for item in history if item.season == season), 0
            )
            start_episode = total_episode + 1 if total_episode else 0
            meta_extra["available_seasons"] = self._extract_available_seasons(mediainfo)
        else:
            season = None
            start_episode = 0

        if seq is not None:
            meta_extra["seq"] = seq
        meta_extra["created_at"] = datetime.now().isoformat(timespec="seconds")

        return {
            "title": mediainfo.title,
            "year": mediainfo.year,
            "mtype": mediainfo.type.value,
            "media_source": MediaSource.TMDB.value,
            "media_id": str(mediainfo.tmdb_id),
            "episode_group": mediainfo.episode_group,
            "season": season,
            "start_episode": start_episode,
            "_meta": meta_extra,
        }

    def get_ignore_keys(self) -> set[tuple[str, str]]:
        _keys = self.get_data("ignore_keys") or []
        return {k for key in _keys if (k := self.parse_key(key))}

    def save_ignore_keys(self, keys: set[tuple[str, str]]):
        _keys = [self.build_key(*key) for key in keys]
        self.save_data("ignore_keys", _keys)

    def update_ignore_keys(self, key: tuple[str, str] | str):
        """将 key 添加到永久忽略列表中"""
        if isinstance(key, str):
            key = self.parse_key(key)
            if not key:
                return
        self.save_ignore_keys(self.get_ignore_keys().union({key}))

    def get_dismissed_markers(self) -> dict[str, str]:
        data = self.get_data("dismissed_markers")
        return dict(data) if isinstance(data, dict) else {}

    def save_dismissed_markers(self, markers: dict[str, str]):
        self.save_data("dismissed_markers", markers)

    def get_collections(self) -> dict[str, dict]:
        return self.get_data("collections") or {}

    def save_collections(self, collections: dict):
        self.save_data("collections", collections)

    def get_subscribe_history(
        self,
        tmdbid: str | None = None,
        type: MediaType | None = None,
        exclude: set[tuple[str, str]] | None = None,
    ) -> list[SubscriptionHistorySnapshot]:
        """通过订阅历史 Oper 查询并投影 TMDB 来源记录。"""
        try:
            filters = SubscriptionHistoryFilter(
                media_source=MediaSource.TMDB if tmdbid else None,
                media_id=tmdbid if tmdbid else None,
                media_types=(type,) if type else (),
            )
            page_size = 200
            page_number = 1
            histories: list[SubscriptionHistorySnapshot] = []
            while True:
                records, total = SubscribeHistoryOper().query(
                    filters=filters,
                    page=QueryPageRequest(
                        page=page_number,
                        count=page_size,
                        sort=QuerySort(
                            field=QuerySortField.ID,
                            direction=QuerySortDirection.ASC,
                        ),
                    ),
                )
                for record in records:
                    snapshot = SubscriptionHistorySnapshot.model_validate(record)
                    if (
                        snapshot.media_source != MediaSource.TMDB
                        or not snapshot.media_id
                    ):
                        continue
                    identity = (snapshot.type, snapshot.media_id)
                    if exclude and identity in exclude:
                        continue
                    histories.append(snapshot)
                if page_number * page_size >= total:
                    break
                page_number += 1
            return histories
        except Exception as e:
            logger.error(f"获取订阅历史失败: {e!s}")
            return []

    @staticmethod
    def build_key(mtype: str, tmdbid: str | int) -> str:
        return f"{mtype}.{tmdbid}"

    @staticmethod
    def parse_key(key_str: str) -> tuple[str, str] | None:
        try:
            type_str, tmdbid_str = key_str.split(".", 1)
            if type_str not in (MediaType.MOVIE.value, MediaType.TV.value) or not tmdbid_str:
                return None
            return type_str, tmdbid_str
        except ValueError:
            return None
        except Exception as e:
            logger.warn(f"解析key失败: {key_str}, 错误: {e!s}")
            return None

    @staticmethod
    def movie_release_info(iso_code: str, note, type_id) -> str:
        type_name = {4: "数字发行", 5: "实体发行", 6: "电视播放"}
        iso_to_country_cn = {
            "US": "美国",
            "GB": "英国",
            "FR": "法国",
            "DE": "德国",
            "JP": "日本",
            "KR": "韩国",
            "CN": "中国",
            "HK": "中国香港",
            "TW": "中国台湾",
        }
        return (
            f"🌍 地区：{iso_to_country_cn.get((iso_code or '').upper(), '未知地区')}\n"
            f"📼 渠道：{note or '未知'}\n"
            f"🏷️ 类型：{type_name.get(int(type_id), '未知发行渠道')}"
        )

    @staticmethod
    def is_date_in_range(
        air_date: datetime | str,
        reference_date: datetime | str | None = None,
        threshold_days: int = 2,
    ) -> bool:
        """两个日期接近或在未来指定天数内"""
        try:
            if isinstance(air_date, datetime):
                date1 = air_date.date()
            elif isinstance(air_date, str):
                date1 = datetime.strptime(air_date[:10], "%Y-%m-%d").date()
            else:
                date1 = datetime.now().date()

            if reference_date is None:
                today = datetime.now().date()
                delta = (date1 - today).days
                return 0 <= delta <= threshold_days

            if isinstance(reference_date, datetime):
                date2 = reference_date.date()
            elif isinstance(reference_date, str):
                date2 = datetime.strptime(reference_date[:10], "%Y-%m-%d").date()
            delta = (date1 - date2).days
            return abs(delta) <= threshold_days

        except (ValueError, TypeError) as e:
            logger.error(f"日期格式错误: {e!s}")
            return False

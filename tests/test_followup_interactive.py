"""FollowUp 交互式订阅单元测试（不依赖完整 MoviePilot 后端，可独立用 pytest/unittest 运行）。"""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


def _load_interactive_module(rel_path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _install_v2_stubs():
    """注入轻量级 MoviePilot V2 模块桩，用于测试 plugins.v2/followup/__init__.py。"""
    saved_modules = dict(sys.modules)

    class MediaType(Enum):
        MOVIE = "电影"
        TV = "电视剧"

    class EventType(Enum):
        PluginAction = "plugin.action"
        MessageAction = "message.action"
        UserMessage = "user.message"
        CommandExcute = "command.excute"

    class NotificationType(Enum):
        Plugin = "插件"

    class SystemConfigKey(Enum):
        UserFilterRuleGroups = "UserFilterRuleGroups"

    class _Event:
        def __init__(self, event_data=None):
            self.event_data = event_data

    class _EventManager:
        def __init__(self):
            self.sent_events = []

        def register(self, etype):
            def decorator(fn):
                return fn
            return decorator

        def send_event(self, etype, data):
            self.sent_events.append((etype, data))

    eventmanager = _EventManager()

    class _FakePluginInputManager:
        def __init__(self):
            self.sessions = {}

        def create_or_replace(self, user_id, plugin_id, channel=None, source=None, username=None, chat_id=None, prompt_id=None, timeout_seconds=120, payload=None):
            self.sessions[str(user_id)] = {
                "plugin_id": plugin_id,
                "channel": channel,
                "source": source,
                "prompt_id": prompt_id,
                "timeout_seconds": timeout_seconds,
                "payload": payload,
            }

        def pop_by_user(self, user_id, channel=None, source=None, chat_id=None):
            return self.sessions.pop(str(user_id), None)

    fake_input_mgr = _FakePluginInputManager()
    subscribe_calls = []

    class _SubscribeChain:
        next_result = (101, "")

        def add(self, **kwargs):
            subscribe_calls.append(kwargs)
            return self.__class__.next_result

    class _SubscribeOper:
        items = []

        def list(self):
            return list(self.__class__.items)

    class _SystemConfigOper:
        rule_groups = [{"name": "4K优先"}, {"name": "中字优先"}]

        def get(self, key):
            if key == SystemConfigKey.UserFilterRuleGroups:
                return list(self.__class__.rule_groups)
            return None

    class _DirectoryHelper:
        dirs = [
            SimpleNamespace(name="剧集盘", download_path="/downloads/tv", media_type="电视剧", storage="local"),
            SimpleNamespace(name="电影盘", download_path="/downloads/movie", media_type="电影", storage="local"),
        ]

        def get_download_dirs(self):
            return list(self.__class__.dirs)

    class _PluginBase:
        def __init__(self):
            self._store = {}
            self.messages = []
            self.chain = SimpleNamespace(
                recognize_media=lambda **kwargs: None,
                delete_message=lambda *a, **kw: True,
            )

        def get_data(self, key=None):
            if key is None:
                return [SimpleNamespace(key=k, value=v) for k, v in self._store.items()]
            return self._store.get(key)

        def save_data(self, key, value):
            self._store[key] = value

        def del_data(self, key):
            self._store.pop(key, None)

        def update_config(self, cfg):
            self._saved_cfg = cfg

        def post_message(self, **kwargs):
            self.messages.append(kwargs)

    class _Logger:
        def info(self, *a, **kw): pass
        def debug(self, *a, **kw): pass
        def warn(self, *a, **kw): pass
        def warning(self, *a, **kw): pass
        def error(self, *a, **kw): pass

    def _make_mod(name, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    _make_mod("apscheduler")
    _make_mod("apscheduler.triggers")
    _make_mod("apscheduler.triggers.cron", CronTrigger=SimpleNamespace(from_crontab=lambda x: x))
    _make_mod("sqlalchemy", tuple_=lambda *a: a)
    _make_mod("sqlalchemy.orm", Session=object)

    class _FakeBaseModel:
        def __init__(self, **kwargs):
            for k, v in self.__class__.__dict__.items():
                if not k.startswith("_") and not callable(v):
                    setattr(self, k, v)
            for k, v in kwargs.items():
                setattr(self, k, v)

        def model_dump(self):
            return dict(self.__dict__)

    _make_mod("pydantic", BaseModel=_FakeBaseModel, Field=lambda default=None, **kw: default)

    _make_mod("app")
    _make_mod("app.chain")
    _make_mod("app.chain.mediaserver", MediaServerChain=lambda: SimpleNamespace(librarys=lambda s: [], items=lambda **kw: []))
    _make_mod("app.chain.subscribe", SubscribeChain=_SubscribeChain)
    _make_mod("app.core")
    _make_mod("app.core.config", global_vars=SimpleNamespace(loop=None))
    _make_mod("app.core.context", MediaInfo=object)
    _make_mod("app.core.event", Event=_Event, eventmanager=eventmanager)
    _make_mod("app.db", db_query=lambda fn: fn)
    _make_mod("app.db.models")
    _make_mod("app.db.models.subscribehistory", SubscribeHistory=object)
    _make_mod("app.db.subscribe_oper", SubscribeOper=_SubscribeOper)
    _make_mod("app.db.systemconfig_oper", SystemConfigOper=_SystemConfigOper)
    _make_mod("app.helper")
    _make_mod("app.helper.directory", DirectoryHelper=_DirectoryHelper)
    _make_mod("app.helper.service", ServiceConfigHelper=SimpleNamespace(get_mediaserver_configs=lambda: []))
    _make_mod("app.helper.interaction", plugin_input_interaction_manager=fake_input_mgr)
    _make_mod("app.log", logger=_Logger())
    _make_mod("app.modules")
    _make_mod("app.modules.themoviedb")
    _make_mod("app.modules.themoviedb.tmdbapi", TmdbApi=lambda: SimpleNamespace())
    _make_mod("app.plugins", _PluginBase=_PluginBase)
    _make_mod("app.schemas")
    _make_mod(
        "app.schemas.types",
        EventType=EventType,
        MediaType=MediaType,
        NotificationType=NotificationType,
        SystemConfigKey=SystemConfigKey,
    )

    return {
        "saved_modules": saved_modules,
        "MediaType": MediaType,
        "Event": _Event,
        "eventmanager": eventmanager,
        "fake_input_mgr": fake_input_mgr,
        "subscribe_calls": subscribe_calls,
        "SubscribeChain": _SubscribeChain,
    }


class TestInteractiveHelpers(unittest.TestCase):
    def setUp(self):
        self.mod = _load_interactive_module("plugins.v2/followup/interactive.py", "followup_interactive_test")

    def test_parse_followup_command(self):
        p = self.mod.parse_followup_command
        self.assertEqual(p(""), ("list", None))
        self.assertEqual(p("1"), ("add", 1))
        self.assertEqual(p("#2"), ("add", 2))
        self.assertEqual(p("订阅 3"), ("add", 3))
        self.assertEqual(p("选 1"), ("cfg", 1))
        self.assertEqual(p("选2"), ("cfg", 2))
        self.assertEqual(p("cfg 4"), ("cfg", 4))
        self.assertEqual(p("略 1"), ("skip", 1))
        self.assertEqual(p("忽略 5"), ("skip", 5))
        self.assertEqual(p("停 2"), ("mute", 2))
        self.assertEqual(p("不再追踪 6"), ("mute", 6))
        self.assertEqual(p("检查"), ("scan", None))
        self.assertEqual(p("帮助"), ("help", None))
        self.assertEqual(p("随便说点啥"), ("invalid", None))

    def test_parse_plain_text_trigger(self):
        t = self.mod.parse_plain_text_trigger
        self.assertEqual(t("续作"), (True, ""))
        self.assertEqual(t("续作 1"), (True, "1"))
        self.assertEqual(t("续作 选 2"), (True, "选 2"))
        self.assertEqual(t("续作略1"), (True, "略1"))
        self.assertEqual(t("夜行杀机"), (False, ""))

    def test_parse_custom_quality_input(self):
        q = self.mod.parse_custom_quality_input
        self.assertEqual(q("0"), ("", "", True))
        self.assertEqual(q("3"), ("4K|2160p|x2160", "WEB-?DL|WEB-?RIP", True))
        self.assertEqual(q("4k remux"), ("4K|2160p|x2160", "Remux", True))
        self.assertEqual(q("分辨率=1080p 质量=WEB-DL"), ("1080[pi]|x1080", "WEB-?DL|WEB-?RIP", True))
        self.assertEqual(q("99"), (None, None, False))


class TestFollowUpV2InteractiveFlow(unittest.TestCase):
    def setUp(self):
        self.env = _install_v2_stubs()
        pkg_name = "followup_v2_pkg"
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(ROOT / "plugins.v2" / "followup")]
        sys.modules[pkg_name] = pkg

        spec_i = importlib.util.spec_from_file_location(
            f"{pkg_name}.interactive", ROOT / "plugins.v2" / "followup" / "interactive.py"
        )
        mod_i = importlib.util.module_from_spec(spec_i)
        sys.modules[f"{pkg_name}.interactive"] = mod_i
        spec_i.loader.exec_module(mod_i)

        spec = importlib.util.spec_from_file_location(
            pkg_name, ROOT / "plugins.v2" / "followup" / "__init__.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = mod
        spec.loader.exec_module(mod)

        self.plugin = mod.FollowUp()
        self.plugin.init_plugin({"enabled": True})
        self.plugin.get_subscribe_history = lambda **kwargs: []
        self.MediaType = self.env["MediaType"]
        self.Event = self.env["Event"]

    def tearDown(self):
        sys.modules.clear()
        sys.modules.update(self.env["saved_modules"])

    def _make_tv_media(self, tmdbid=1001, season=1, ep=10, air_date="2026-12-24"):
        return SimpleNamespace(
            title="夜行杀机",
            year="2026",
            title_year="夜行杀机 (2026)",
            type=self.MediaType.TV,
            tmdb_id=tmdbid,
            douban_id=None,
            bangumi_id=None,
            episode_group=None,
            number_of_seasons=2,
            season_info=[
                {"season_number": 1, "episode_count": 10, "name": "第 1 季"},
                {"season_number": 2, "episode_count": 8, "name": "第 2 季"},
            ],
            next_episode_to_air={
                "season_number": season,
                "episode_number": ep,
                "name": "善有恶报",
                "air_date": air_date,
            },
        )

    def test_one_click_subscribe_via_wecom_command(self):
        self.plugin._handle_tv_show(self._make_tv_media())
        self.assertEqual(len(self.plugin.messages), 1)
        self.assertIn("/fu 1", self.plugin.messages[0]["text"])

        # 企业微信回复 `/fu 1`
        self.plugin.action_event_handler(
            self.Event({"action": "follow_up_ui", "arg_str": "1", "channel": "WeChat", "user": "u1"})
        )
        self.assertEqual(len(self.env["subscribe_calls"]), 1)
        call = self.env["subscribe_calls"][0]
        self.assertEqual(call["title"], "夜行杀机")
        self.assertEqual(call["season"], 1)
        self.assertEqual(call["tmdbid"], 1001)
        self.assertIn("订阅成功", self.plugin.messages[-1]["title"])
        self.assertEqual(self.plugin.list_pending_items(), [])

    def test_interactive_config_wizard_end_to_end(self):
        self.plugin._handle_tv_show(self._make_tv_media())

        # 1. 进入配置向导 `/fu 选 1`
        self.plugin.action_event_handler(
            self.Event({"action": "follow_up_ui", "arg_str": "选 1", "channel": "WeChat", "user": "u1"})
        )
        self.assertIn("u1", self.env["fake_input_mgr"].sessions)
        self.assertIn("订阅配置", self.plugin.messages[-1]["title"])

        def send_input(txt):
            self.plugin.message_action(
                self.Event(
                    {
                        "plugin_id": "FollowUp",
                        "text": "plugin_input|req1",
                        "input_text": txt,
                        "channel": "WeChat",
                        "userid": "u1",
                    }
                )
            )

        # 2. 改季数为第 2 季
        send_input("1")
        send_input("2")
        # 3. 改起始集为第 3 集
        send_input("2")
        send_input("3")
        # 4. 改质量分辨率为 4K + WEB-DL (预设 3)
        send_input("3")
        send_input("3")
        # 5. 开启分集洗版 (选项 2)
        send_input("4")
        send_input("2")
        # 6. 选择过滤规则组 1,2
        send_input("5")
        send_input("1,2")
        # 7. 选择保存路径 1 (/downloads/tv)
        send_input("6")
        send_input("1")
        # 8. 确认提交 (0)
        send_input("0")

        self.assertEqual(len(self.env["subscribe_calls"]), 1)
        call = self.env["subscribe_calls"][0]
        self.assertEqual(call["season"], 2)
        self.assertEqual(call["start_episode"], 3)
        self.assertEqual(call["resolution"], "4K|2160p|x2160")
        self.assertEqual(call["quality"], "WEB-?DL|WEB-?RIP")
        self.assertEqual(call["best_version"], 1)
        self.assertEqual(call["best_version_full"], 0)
        self.assertEqual(call["filter_groups"], ["4K优先", "中字优先"])
        self.assertEqual(call["save_path"], "/downloads/tv")
        self.assertNotIn("u1", self.env["fake_input_mgr"].sessions)

    def test_skip_once_keeps_tracking_for_next_episode(self):
        self.plugin._handle_tv_show(self._make_tv_media(season=1, ep=10, air_date="2026-12-24"))
        self.assertEqual(len(self.plugin.messages), 1)

        # 忽略本次
        self.plugin.action_event_handler(
            self.Event({"action": "follow_up_ui", "arg_str": "略 1", "channel": "WeChat", "user": "u1"})
        )
        self.assertEqual(self.plugin.get_ignore_keys(), set())
        self.assertEqual(self.plugin.list_pending_items(), [])

        # 同一集再次扫描 -> 不重复提醒
        before = len(self.plugin.messages)
        self.plugin._handle_tv_show(self._make_tv_media(season=1, ep=10, air_date="2026-12-24"))
        self.assertEqual(len(self.plugin.messages), before)

        # 下一季新集出现 -> 自动重新提醒
        self.plugin._handle_tv_show(self._make_tv_media(season=2, ep=1, air_date="2027-01-10"))
        self.assertEqual(len(self.plugin.messages), before + 1)
        self.assertIn("S02E01", self.plugin.messages[-1]["title"])

    def test_mute_series_permanently_disables_movie_collection(self):
        self.plugin.save_collections({"999": {"follow_up": True, "name": "黑客帝国系列", "parts": ["电影.603", "电影.604"]}})
        movie = SimpleNamespace(
            title="黑客帝国5",
            year="2027",
            title_year="黑客帝国5 (2027)",
            type=self.MediaType.MOVIE,
            tmdb_id=604,
            douban_id=None,
            bangumi_id=None,
            episode_group=None,
            number_of_seasons=None,
        )
        self.plugin._send_menu_message(
            movie,
            "🆕 黑客帝国系列 有新的电影即将上线！",
            "🎬 最新电影：黑客帝国5 (2027)",
            meta_extra={"collection_id": "999", "collection_name": "黑客帝国系列", "air_date": "2027-05-01"},
        )
        self.plugin.action_event_handler(
            self.Event({"action": "follow_up_ui", "arg_str": "停 1", "channel": "WeChat", "user": "u1"})
        )
        self.assertIn(("电影", 604), self.plugin.get_ignore_keys())
        self.assertFalse(self.plugin.get_collections()["999"]["follow_up"])

    def test_slash_command_during_session_releases_and_forwards(self):
        self.plugin._handle_tv_show(self._make_tv_media())
        self.plugin.action_event_handler(
            self.Event({"action": "follow_up_ui", "arg_str": "", "channel": "WeChat", "user": "u1"})
        )
        self.assertIn("u1", self.env["fake_input_mgr"].sessions)

        # 会话中用户输入其他系统命令 `/subscribes`
        self.plugin.message_action(
            self.Event(
                {
                    "plugin_id": "FollowUp",
                    "text": "plugin_input|req2",
                    "input_text": "/subscribes",
                    "channel": "WeChat",
                    "userid": "u1",
                }
            )
        )
        self.assertNotIn("u1", self.env["fake_input_mgr"].sessions)
        self.assertEqual(len(self.env["eventmanager"].sent_events), 1)
        self.assertEqual(self.env["eventmanager"].sent_events[0][1]["cmd"], "/subscribes")


if __name__ == "__main__":
    unittest.main()

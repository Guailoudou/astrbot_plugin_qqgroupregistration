"""不依赖真实 AstrBot / NapCat 的单元测试：stub 掉 astrbot 包后导入 main。"""

import asyncio
import importlib.util
import json
import sys
import time
import types
from pathlib import Path

import pytest


def _install_astrbot_stub(tmp_path: Path):
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.AstrBotConfig = dict
    api.logger = types.SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
    )
    event_mod = types.ModuleType("astrbot.api.event")

    class AstrMessageEvent:  # 仅作类型占位
        pass

    def _command(name, alias=None):
        def deco(fn):
            fn._command = name
            return fn

        return deco

    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.filter = types.SimpleNamespace(command=_command)

    star_mod = types.ModuleType("astrbot.api.star")

    class Star:
        def __init__(self, context, config=None):
            self.context = context

    class StarTools:
        @staticmethod
        def get_data_dir(plugin_name=None):
            path = tmp_path / "plugin_data" / (plugin_name or "plugin")
            path.mkdir(parents=True, exist_ok=True)
            return path

    star_mod.Context = object
    star_mod.Star = Star
    star_mod.StarTools = StarTools

    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event_mod,
            "astrbot.api.star": star_mod,
        }
    )
    # astrbot.api.web 在 stub 环境不存在，main.py 应能容错导入
    sys.modules.pop("astrbot.api.web", None)


def _load_plugin_module(tmp_path: Path):
    _install_astrbot_stub(tmp_path)
    main_py = Path(__file__).resolve().parent.parent / "main.py"
    spec = importlib.util.spec_from_file_location("plugin_main", main_py)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeBot:
    def __init__(self, member):
        self.member = member
        self.calls = []

    async def call_action(self, action, **params):
        self.calls.append((action, params))
        return self.member


class FakeEvent:
    def __init__(
        self,
        group_id="987654321",
        user_id="123456",
        member=None,
        message_str="/报名",
        admin=False,
    ):
        self._group_id = group_id
        self._user_id = user_id
        self.message_str = message_str
        self._admin = admin
        self.bot = FakeBot(member or {})

    def get_group_id(self):
        return self._group_id

    def get_sender_id(self):
        return self._user_id

    def get_sender_name(self):
        return "小明"

    def is_admin(self):
        return self._admin

    def plain_result(self, text):
        return text


async def _collect(agen):
    return [item async for item in agen]


def _make_plugin(tmp_path, config=None):
    module = _load_plugin_module(tmp_path)
    cfg = {"purpose": "周年庆抽奖报名", "api_enabled": False}
    cfg.update(config or {})
    plugin = module.QQGroupRegistrationPlugin(context=object(), config=cfg)
    return module, plugin


def _member(level="12", join_days_ago=400, role="member"):
    return {
        "user_id": 123456,
        "nickname": "小明",
        "card": "群名片",
        "level": level,
        "role": role,
        "title": "",
        "join_time": int(time.time()) - join_days_ago * 86400,
    }


def test_register_success_and_payload(tmp_path):
    _, plugin = _make_plugin(tmp_path, {"min_group_level": 5, "min_join_days": 30})
    event = FakeEvent(member=_member())
    replies = asyncio.run(_collect(plugin.register(event)))
    assert "报名成功" in replies[0]
    assert event.bot.calls[0][0] == "get_group_member_info"
    assert event.bot.calls[0][1]["group_id"] == 987654321

    payload = plugin._payload()
    assert payload["purpose"] == "周年庆抽奖报名"
    assert payload["total"] == 1
    user = payload["users"][0]
    assert user["qq"] == "123456"
    assert user["group_level"] == 12
    assert user["registered_at"] > 0
    assert user["join_days"] >= 399

    saved = json.loads(plugin.data_file.read_text(encoding="utf-8"))
    assert saved["total"] == 1
    assert "123456" in saved["users"]


def test_register_rejected_by_level_and_join_time(tmp_path):
    _, plugin = _make_plugin(tmp_path, {"min_group_level": 20})
    replies = asyncio.run(
        _collect(plugin.register(FakeEvent(member=_member(level="3"))))
    )
    assert "群等级不足" in replies[0]
    assert plugin._payload()["total"] == 0

    _, plugin2 = _make_plugin(tmp_path / "b", {"min_join_days": 365})
    replies = asyncio.run(
        _collect(plugin2.register(FakeEvent(member=_member(join_days_ago=10))))
    )
    assert "入群时间不足" in replies[0]

    _, plugin3 = _make_plugin(tmp_path / "c", {"join_before_date": "2020-01-01"})
    replies = asyncio.run(_collect(plugin3.register(FakeEvent(member=_member()))))
    assert "入群时间不符合要求" in replies[0]


def test_duplicate_and_cancel(tmp_path):
    _, plugin = _make_plugin(tmp_path)
    asyncio.run(_collect(plugin.register(FakeEvent(member=_member()))))
    replies = asyncio.run(_collect(plugin.register(FakeEvent(member=_member()))))
    assert "已经报名" in replies[0]
    replies = asyncio.run(_collect(plugin.unregister(FakeEvent(member=_member()))))
    assert "已取消" in replies[0]
    assert plugin._payload()["total"] == 0


def test_admin_set_purpose_group_admin(tmp_path):
    _, plugin = _make_plugin(tmp_path)
    # 群管理员（role=admin）可改报名目的，目的可含空格
    event = FakeEvent(
        member=_member(role="admin"),
        message_str="/设置报名目的 新年活动 报名",
    )
    replies = asyncio.run(_collect(plugin.set_purpose(event)))
    assert "新年活动 报名" in replies[0]
    assert plugin.purpose == "新年活动 报名"

    # 普通成员不行
    event2 = FakeEvent(member=_member(role="member"), message_str="/设置报名目的 乱改")
    replies = asyncio.run(_collect(plugin.set_purpose(event2)))
    assert "仅管理员" in replies[0]
    assert plugin.purpose == "新年活动 报名"


def test_api_token_check(tmp_path):
    _, plugin = _make_plugin(tmp_path, {"api_token": "s3cret"})
    assert plugin._api_authorized({"Authorization": "Bearer s3cret"})
    assert plugin._api_authorized({"X-API-Token": "s3cret"})
    assert not plugin._api_authorized({"Authorization": "Bearer wrong"})
    assert not plugin._api_authorized({})


def test_external_api_endpoints(tmp_path):
    pytest.importorskip("aiohttp")

    _, plugin = _make_plugin(
        tmp_path,
        {
            "api_enabled": True,
            "api_host": "127.0.0.1",
            "api_port": 0,
            "api_token": "tok",
        },
    )
    asyncio.run(_collect(plugin.register(FakeEvent(member=_member()))))

    async def run():
        await plugin._start_external_api()
        try:
            # 从 runner 拿到实际监听端口
            site = next(iter(plugin._api_runner.sites))
            port = site._server.sockets[0].getsockname()[1]
            from aiohttp import ClientSession

            async with ClientSession() as session:
                async with session.get(
                    f"http://127.0.0.1:{port}/api/registrations"
                ) as resp:
                    assert resp.status == 401
                async with session.get(
                    f"http://127.0.0.1:{port}/api/registrations",
                    headers={"Authorization": "Bearer tok"},
                ) as resp:
                    assert resp.status == 200
                    data = await resp.json()
                    assert data["purpose"] == "周年庆抽奖报名"
                    assert data["total"] == 1
                    assert data["users"][0]["qq"] == "123456"
                async with session.get(
                    f"http://127.0.0.1:{port}/api/registrations/123456",
                    headers={"X-API-Token": "tok"},
                ) as resp:
                    assert resp.status == 200
                    assert (await resp.json())["user"]["qq"] == "123456"
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_deadline_passed_rejects_and_future_allows(tmp_path):
    past = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 3600))
    _, plugin = _make_plugin(tmp_path, {"registration_deadline": past})
    replies = asyncio.run(_collect(plugin.register(FakeEvent(member=_member()))))
    assert "报名已截止" in replies[0]
    payload = plugin._payload()
    assert payload["registration_open"] is False
    assert payload["registration_deadline_ts"] > 0
    assert payload["total"] == 0

    future = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + 86400))
    _, plugin2 = _make_plugin(tmp_path / "b", {"registration_deadline": future})
    replies = asyncio.run(_collect(plugin2.register(FakeEvent(member=_member()))))
    assert "报名成功" in replies[0]
    assert "报名截止" in replies[0]
    assert plugin2._payload()["registration_open"] is True


def test_admin_set_and_clear_deadline(tmp_path):
    module, plugin = _make_plugin(tmp_path)
    event = FakeEvent(
        member=_member(role="admin"),
        message_str="/设置报名截止时间 2099-12-31 20:00",
    )
    replies = asyncio.run(_collect(plugin.set_deadline(event)))
    assert "2099-12-31 20:00:00" in replies[0]
    assert plugin._deadline_ts() == module._parse_deadline("2099-12-31 20:00")

    # 只填日期按当天 23:59:59
    event2 = FakeEvent(
        member=_member(role="owner"), message_str="/设置报名截止时间 2099-12-31"
    )
    replies = asyncio.run(_collect(plugin.set_deadline(event2)))
    assert "2099-12-31 23:59:59" in replies[0]

    event3 = FakeEvent(member=_member(role="admin"), message_str="/设置报名截止时间 无")
    replies = asyncio.run(_collect(plugin.set_deadline(event3)))
    assert "已取消" in replies[0]
    assert plugin._deadline_ts() == 0

    # 普通成员不能改，格式错误有提示
    event4 = FakeEvent(
        member=_member(role="member"),
        message_str="/设置报名截止时间 2099-01-01 00:00",
    )
    replies = asyncio.run(_collect(plugin.set_deadline(event4)))
    assert "仅管理员" in replies[0]


def test_allowed_groups_commands(tmp_path):
    _, plugin = _make_plugin(tmp_path)
    admin = _member(role="admin")

    # 添加当前群（默认全部群 -> 仅该群）
    replies = asyncio.run(
        _collect(
            plugin.add_allowed_group(FakeEvent(member=admin, message_str="/添加报名群"))
        )
    )
    assert "987654321" in replies[0]
    assert plugin._allowed_groups() == ["987654321"]

    # 添加指定群
    replies = asyncio.run(
        _collect(
            plugin.add_allowed_group(
                FakeEvent(member=admin, message_str="/添加报名群 111222333")
            )
        )
    )
    assert plugin._allowed_groups() == ["987654321", "111222333"]
    assert plugin._payload()["allowed_groups"] == ["987654321", "111222333"]

    # 不在允许列表的群不能报名
    replies = asyncio.run(
        _collect(plugin.register(FakeEvent(group_id="555000111", member=_member())))
    )
    assert "本群未开启报名" in replies[0]

    # 整体设置 + 恢复全部
    replies = asyncio.run(
        _collect(
            plugin.set_allowed_groups(
                FakeEvent(member=admin, message_str="/设置允许报名的群 10001 10002")
            )
        )
    )
    assert plugin._allowed_groups() == ["10001", "10002"]
    replies = asyncio.run(
        _collect(
            plugin.remove_allowed_group(
                FakeEvent(member=admin, message_str="/删除报名群 10001")
            )
        )
    )
    assert plugin._allowed_groups() == ["10002"]
    replies = asyncio.run(
        _collect(
            plugin.set_allowed_groups(
                FakeEvent(member=admin, message_str="/设置允许报名的群 全部")
            )
        )
    )
    assert "全部群" in replies[0]
    assert plugin._allowed_groups() == []

    # 普通成员不能改，非法群号有提示
    replies = asyncio.run(
        _collect(
            plugin.add_allowed_group(
                FakeEvent(member=_member(role="member"), message_str="/添加报名群")
            )
        )
    )
    assert "仅管理员" in replies[0]
    replies = asyncio.run(
        _collect(
            plugin.add_allowed_group(
                FakeEvent(member=admin, message_str="/添加报名群 abc")
            )
        )
    )
    assert "纯数字" in replies[0]

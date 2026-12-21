"""QQ 群报名插件（AstrBot + NapCat / OneBot v11）。

基于 astrbot_plugin_simplegrouplottery 的思路重写：
- 管理员自定义报名目的、开关、群等级 / 入群时间等参与门槛；
- 群成员发送「报名」后，通过 NapCat 的 get_group_member_info
  校验群等级与入群时间，成功后记录 QQ 号与报名时间；
- 提供对外 HTTP API，查询报名目的、总人数与全部报名用户信息。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

try:  # AstrBot >= 4.30 的插件 Web API 辅助函数；旧版本没有也不影响独立 API
    from astrbot.api.web import json_response, request
except Exception:  # pragma: no cover - 旧版 AstrBot 兼容
    json_response = None  # type: ignore[assignment]
    request = None  # type: ignore[assignment]

PLUGIN_NAME = "astrbot_plugin_qqgroupregistration"

DEFAULTS: dict[str, Any] = {
    "purpose": "群活动报名",
    "registration_open": True,
    "registration_deadline": "",
    "allowed_groups": [],
    "min_group_level": 0,
    "min_join_days": 0,
    "join_before_date": "",
    "max_participants": 0,
    "allow_group_admins": True,
    "api_enabled": True,
    "api_host": "127.0.0.1",
    "api_port": 8765,
    "api_token": "",
    "api_cors_origin": "",
}


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _iso(ts: int | float) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="seconds")


def _fmt_ts(ts: int | float) -> str:
    if not ts:
        return "未知"
    return datetime.fromtimestamp(float(ts)).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _parse_deadline(value: Any) -> int:
    """解析报名截止时间，返回时间戳；无法解析返回 0。

    支持 ``YYYY-MM-DD HH:MM[:SS]``、``YYYY-MM-DDTHH:MM[:SS]``、
    仅日期 ``YYYY-MM-DD``（按当天 23:59:59）、以及 Unix 时间戳。
    时间按 AstrBot 所在机器的本地时区理解。
    """
    text = str(value or "").strip()
    if not text:
        return 0
    if text.isdigit() and len(text) >= 10:
        return int(text)
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
    ):
        try:
            return int(datetime.strptime(text, fmt).astimezone().timestamp())
        except ValueError:
            continue
    try:
        day = datetime.strptime(text, "%Y-%m-%d").astimezone()
        return int(day.timestamp()) + 86399
    except ValueError:
        return 0


class QQGroupRegistrationPlugin(Star):
    """QQ 群报名：门槛校验 + 名单收集 + 对外查询 API。"""

    def __init__(self, context: Context, config: AstrBotConfig | dict | None = None):
        super().__init__(context)
        self.config: Any = config if config is not None else {}
        try:
            self.data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        except Exception:
            self.data_dir = Path("data") / "plugin_data" / PLUGIN_NAME
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.data_file = self.data_dir / "registrations.json"
        self._lock = asyncio.Lock()
        # qq(str) -> record(dict)
        self.registrations: dict[str, dict[str, Any]] = {}
        self._api_runner: Any = None
        self._load()

    # ------------------------------------------------------------------ 配置
    def _cfg(self, key: str) -> Any:
        try:
            value = self.config.get(key, DEFAULTS[key])  # type: ignore[attr-defined]
        except Exception:
            value = DEFAULTS[key]
        return DEFAULTS[key] if value is None else value

    def _set_cfg(self, key: str, value: Any) -> None:
        try:
            self.config[key] = value
            save = getattr(self.config, "save_config", None)
            if callable(save):
                save()
        except Exception as e:  # 配置保存失败不阻断指令本身
            logger.warning(f"[{PLUGIN_NAME}] 保存配置失败 {key}={value!r}: {e}")

    @property
    def purpose(self) -> str:
        return str(self._cfg("purpose") or "群活动报名").strip() or "群活动报名"

    def _deadline_ts(self) -> int:
        raw = str(self._cfg("registration_deadline") or "").strip()
        if not raw:
            return 0
        ts = _parse_deadline(raw)
        if not ts:
            logger.warning(
                f"[{PLUGIN_NAME}] registration_deadline 格式错误: {raw!r}，已忽略"
            )
        return ts

    def _is_open(self, now: int | None = None) -> bool:
        """报名是否开放：开关打开且未过截止时间。"""
        if not bool(self._cfg("registration_open")):
            return False
        deadline = self._deadline_ts()
        return not deadline or (now or int(time.time())) <= deadline

    def _allowed_groups(self) -> list[str]:
        """允许报名的群号列表；空列表表示全部群都可报名。"""
        groups: list[str] = []
        for g in self._cfg("allowed_groups") or []:
            gid = str(g).strip()
            if gid and gid not in groups:
                groups.append(gid)
        return groups

    def _fmt_allowed_groups(self) -> str:
        groups = self._allowed_groups()
        return "全部群" if not groups else "、".join(groups)

    # ------------------------------------------------------------------ 存储
    def _load(self) -> None:
        if not self.data_file.exists():
            self.registrations = {}
            return
        try:
            data = json.loads(self.data_file.read_text(encoding="utf-8"))
            users = data.get("users", data) if isinstance(data, dict) else {}
            if isinstance(users, list):  # 兼容列表格式
                users = {
                    str(u.get("qq") or u.get("user_id")): u
                    for u in users
                    if isinstance(u, dict)
                }
            self.registrations = {
                str(k): v for k, v in users.items() if isinstance(v, dict)
            }
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] 读取报名数据失败，已备份损坏文件: {e}")
            try:
                self.data_file.replace(
                    self.data_file.with_suffix(f".corrupt-{int(time.time())}.json")
                )
            except Exception:
                pass
            self.registrations = {}

    def _save_locked(self) -> None:
        """调用方需持有 self._lock。原子写，避免中途崩溃写坏名单。"""
        payload = {
            "purpose": self.purpose,
            "total": len(self.registrations),
            "users": self.registrations,
        }
        tmp = self.data_file.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, self.data_file)

    # ------------------------------------------------------------- NapCat API
    async def _get_member_info(
        self, event: AstrMessageEvent, group_id: str, user_id: str
    ) -> dict[str, Any] | None:
        """通过 NapCat（OneBot v11）get_group_member_info 取群成员信息。"""
        bot = getattr(event, "bot", None)
        if bot is None:
            return None
        params = {
            "group_id": _to_int(group_id),
            "user_id": _to_int(user_id),
            "no_cache": True,
        }
        try:
            if hasattr(bot, "call_action"):
                ret = await bot.call_action("get_group_member_info", **params)
            elif hasattr(bot, "get_group_member_info"):
                ret = await bot.get_group_member_info(**params)
            else:
                return None
        except Exception as e:
            logger.warning(
                f"[{PLUGIN_NAME}] get_group_member_info 失败 "
                f"group={group_id} user={user_id}: {e}"
            )
            return None
        if isinstance(ret, dict):
            data = ret.get("data", ret)
            return data if isinstance(data, dict) else None
        return None

    @staticmethod
    def _member_level(member: dict[str, Any]) -> int | None:
        for key in ("level", "member_level", "group_level"):
            if member.get(key) not in (None, ""):
                return (
                    _to_int(member.get(key), -1)
                    if str(member.get(key)).strip().lstrip("-").isdigit()
                    else None
                )
        return None

    @staticmethod
    def _member_join_time(member: dict[str, Any]) -> int:
        return _to_int(member.get("join_time") or member.get("join_timestamp"), 0)

    def _check_eligibility(
        self, member: dict[str, Any], now: int | None = None
    ) -> tuple[str | None, int | None, int]:
        """返回 (不通过原因或 None, 群等级, 入群时间戳)。"""
        now = now or int(time.time())
        level = self._member_level(member)
        join_time = self._member_join_time(member)

        min_level = _to_int(self._cfg("min_group_level"))
        if min_level > 0:
            if level is None:
                return "无法获取你的群等级，暂时不能报名，请稍后再试", level, join_time
            if level < min_level:
                return (
                    f"群等级不足：当前 {level} 级，需要至少 {min_level} 级",
                    level,
                    join_time,
                )

        min_join_days = _to_int(self._cfg("min_join_days"))
        if min_join_days > 0:
            if not join_time:
                return (
                    "无法获取你的入群时间，暂时不能报名，请稍后再试",
                    level,
                    join_time,
                )
            joined_days = (now - join_time) // 86400
            if joined_days < min_join_days:
                return (
                    f"入群时间不足：已入群 {joined_days} 天，"
                    f"需要至少 {min_join_days} 天",
                    level,
                    join_time,
                )

        join_before = str(self._cfg("join_before_date") or "").strip()
        if join_before:
            try:
                deadline = datetime.strptime(join_before, "%Y-%m-%d").astimezone()
                deadline_ts = int(deadline.timestamp()) + 86399  # 当天 23:59:59
            except ValueError:
                logger.warning(
                    f"[{PLUGIN_NAME}] join_before_date 格式错误: {join_before!r}，已忽略"
                )
                deadline_ts = 0
            if deadline_ts:
                if not join_time:
                    return (
                        "无法获取你的入群时间，暂时不能报名，请稍后再试",
                        level,
                        join_time,
                    )
                if join_time > deadline_ts:
                    return (
                        f"入群时间不符合要求：需要在 {join_before} 及之前入群，"
                        f"你于 {_fmt_ts(join_time)} 入群",
                        level,
                        join_time,
                    )
        return None, level, join_time

    async def _is_admin(self, event: AstrMessageEvent) -> bool:
        """AstrBot 管理员，或（可配置）QQ 群主 / 群管理员。"""
        try:
            if event.is_admin():
                return True
        except Exception:
            pass
        if not bool(self._cfg("allow_group_admins")):
            return False
        group_id = event.get_group_id()
        user_id = event.get_sender_id()
        if not group_id or not user_id:
            return False
        member = await self._get_member_info(event, group_id, user_id)
        return bool(member) and str(member.get("role", "")) in ("owner", "admin")

    @staticmethod
    def _rest_text(event: AstrMessageEvent) -> str:
        """取指令名之后的全部文本（报名目的等可含空格）。"""
        text = (event.message_str or "").strip()
        text = re.sub(r"^[/#!！。.\s]+", "", text)
        parts = text.split(None, 1)
        return parts[1].strip() if len(parts) > 1 else ""

    # ---------------------------------------------------------------- 生命周期
    async def initialize(self):
        self._register_dashboard_api()
        await self._start_external_api()
        logger.info(
            f"[{PLUGIN_NAME}] 初始化完成，报名目的={self.purpose!r}，"
            f"已报名 {len(self.registrations)} 人"
        )

    async def terminate(self):
        if self._api_runner is not None:
            try:
                await self._api_runner.cleanup()
            except Exception:
                pass
            self._api_runner = None
        logger.info(f"[{PLUGIN_NAME}] 已卸载")

    # ------------------------------------------------------------------ 报名
    @filter.command("报名", alias={"参加报名", "我要报名", "register"})
    async def register(self, event: AstrMessageEvent):
        """报名参加当前活动（需满足群等级 / 入群时间门槛）"""
        group_id = event.get_group_id()
        user_id = event.get_sender_id()
        if not group_id:
            yield event.plain_result("请在 QQ 群内发送「报名」")
            return
        deadline = self._deadline_ts()
        if deadline and int(time.time()) > deadline:
            yield event.plain_result(
                f"「{self.purpose}」报名已截止（截止时间 {_fmt_ts(deadline)}）"
            )
            return
        if not bool(self._cfg("registration_open")):
            yield event.plain_result(f"「{self.purpose}」报名尚未开启或已关闭")
            return
        allowed = self._allowed_groups()
        if allowed and str(group_id) not in allowed:
            yield event.plain_result("本群未开启报名")
            return
        if str(user_id) in self.registrations:
            rec = self.registrations[str(user_id)]
            yield event.plain_result(
                f"你已经报名「{self.purpose}」了，报名时间 {_fmt_ts(rec.get('registered_at', 0))}，请勿重复报名"
            )
            return
        max_participants = _to_int(self._cfg("max_participants"))
        if max_participants > 0 and len(self.registrations) >= max_participants:
            yield event.plain_result(
                f"「{self.purpose}」报名人数已满（{max_participants} 人）"
            )
            return

        member = await self._get_member_info(event, group_id, user_id)
        if member is None:
            yield event.plain_result(
                "无法通过 NapCat 获取你的群成员信息，报名失败，请稍后再试"
            )
            return
        reason, level, join_time = self._check_eligibility(member)
        if reason:
            yield event.plain_result(f"报名失败：{reason}")
            return

        now = int(time.time())
        record = {
            "user_id": str(user_id),
            "qq": str(user_id),
            "nickname": str(member.get("nickname") or event.get_sender_name() or ""),
            "card": str(member.get("card") or ""),
            "group_id": str(group_id),
            "group_level": level,
            "role": str(member.get("role") or "member"),
            "title": str(member.get("title") or ""),
            "join_time": join_time,
            "join_time_iso": _iso(join_time),
            "registered_at": now,
            "registered_at_iso": _iso(now),
            "purpose": self.purpose,
        }
        async with self._lock:
            if str(user_id) in self.registrations:  # 并发防重复
                yield event.plain_result(
                    f"你已经报名「{self.purpose}」了，请勿重复报名"
                )
                return
            self.registrations[str(user_id)] = record
            self._save_locked()
        deadline_line = f"\n报名截止：{_fmt_ts(deadline)}" if deadline else ""
        yield event.plain_result(
            f"报名成功！「{self.purpose}」\n"
            f"QQ：{user_id}\n报名时间：{_fmt_ts(now)}{deadline_line}\n"
            f"当前已报名 {len(self.registrations)} 人"
        )

    @filter.command("取消报名", alias={"退出报名", "unregister"})
    async def unregister(self, event: AstrMessageEvent):
        """取消自己的报名"""
        user_id = str(event.get_sender_id())
        async with self._lock:
            rec = self.registrations.pop(user_id, None)
            if rec is not None:
                self._save_locked()
        if rec is None:
            yield event.plain_result("你还没有报名")
        else:
            yield event.plain_result(
                f"已取消「{self.purpose}」报名，当前已报名 {len(self.registrations)} 人"
            )

    @filter.command("报名状态", alias={"我的报名"})
    async def my_status(self, event: AstrMessageEvent):
        """查看自己的报名状态"""
        rec = self.registrations.get(str(event.get_sender_id()))
        if rec is None:
            yield event.plain_result(
                f"你还没有报名「{self.purpose}」，发送「报名」即可参加"
            )
            return
        yield event.plain_result(
            f"你已报名「{self.purpose}」\n"
            f"QQ：{rec.get('qq')}\n群号：{rec.get('group_id')}\n"
            f"群等级：{rec.get('group_level')}\n"
            f"入群时间：{_fmt_ts(rec.get('join_time', 0))}\n"
            f"报名时间：{_fmt_ts(rec.get('registered_at', 0))}"
        )

    @filter.command("报名信息", alias={"报名设置", "报名人数"})
    async def info(self, event: AstrMessageEvent):
        """查看报名目的、门槛与当前人数"""
        deadline = self._deadline_ts()
        if deadline and int(time.time()) > deadline:
            status = "已截止"
        elif self._is_open():
            status = "开放报名"
        else:
            status = "已关闭"
        lines = [
            f"报名目的：{self.purpose}",
            f"状态：{status}",
            f"已报名：{len(self.registrations)} 人",
        ]
        if deadline:
            lines.append(f"报名截止：{_fmt_ts(deadline)}")
        lines.append(f"允许报名的群：{self._fmt_allowed_groups()}")
        if _to_int(self._cfg("min_group_level")) > 0:
            lines.append(f"群等级要求：至少 {_to_int(self._cfg('min_group_level'))} 级")
        if _to_int(self._cfg("min_join_days")) > 0:
            lines.append(
                f"入群时间要求：至少入群 {_to_int(self._cfg('min_join_days'))} 天"
            )
        if str(self._cfg("join_before_date") or "").strip():
            lines.append(f"入群时间要求：{self._cfg('join_before_date')} 及之前入群")
        if _to_int(self._cfg("max_participants")) > 0:
            lines.append(f"人数上限：{_to_int(self._cfg('max_participants'))} 人")
        lines.append("发送「报名」参加，发送「取消报名」退出")
        yield event.plain_result("\n".join(lines))

    # -------------------------------------------------------------- 管理指令
    async def _require_admin(self, event: AstrMessageEvent) -> bool:
        return await self._is_admin(event)

    @filter.command("设置报名目的")
    async def set_purpose(self, event: AstrMessageEvent):
        """管理员：设置报名目的，如 /设置报名目的 周年庆抽奖报名"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可设置报名目的")
            return
        purpose = self._rest_text(event)
        if not purpose:
            yield event.plain_result(
                f"当前报名目的：{self.purpose}\n用法：/设置报名目的 <目的>"
            )
            return
        self._set_cfg("purpose", purpose)
        yield event.plain_result(f"报名目的已设置为：{purpose}")

    @filter.command("开启报名")
    async def open_registration(self, event: AstrMessageEvent):
        """管理员：开启报名"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可开启报名")
            return
        self._set_cfg("registration_open", True)
        deadline = self._deadline_ts()
        if deadline and int(time.time()) > deadline:
            yield event.plain_result(
                f"报名开关已开启，但截止时间 {_fmt_ts(deadline)} 已过，"
                "请先用 /设置报名截止时间 修改或取消截止时间"
            )
            return
        deadline_line = f"，截止 {_fmt_ts(deadline)}" if deadline else ""
        yield event.plain_result(
            f"「{self.purpose}」报名已开启{deadline_line}，发送「报名」即可参加"
        )

    @filter.command("关闭报名")
    async def close_registration(self, event: AstrMessageEvent):
        """管理员：关闭报名"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可关闭报名")
            return
        self._set_cfg("registration_open", False)
        yield event.plain_result(
            f"「{self.purpose}」报名已关闭，共 {len(self.registrations)} 人报名"
        )

    @filter.command("设置报名截止时间", alias={"设置截止时间"})
    async def set_deadline(self, event: AstrMessageEvent):
        """管理员：设置报名截止时间，如 /设置报名截止时间 2026-12-31 20:00；填「无」取消"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可设置报名截止时间")
            return
        value = self._rest_text(event)
        if value in ("无", "取消", "none"):
            self._set_cfg("registration_deadline", "")
            yield event.plain_result("已取消报名截止时间")
            return
        if not value:
            deadline = self._deadline_ts()
            current = _fmt_ts(deadline) if deadline else "未设置"
            yield event.plain_result(
                f"当前报名截止时间：{current}\n"
                "用法：/设置报名截止时间 2026-12-31 20:00（只填日期按当天 23:59:59），"
                "/设置报名截止时间 无 取消"
            )
            return
        ts = _parse_deadline(value)
        if not ts:
            yield event.plain_result(
                "时间格式应为 YYYY-MM-DD HH:MM，如 /设置报名截止时间 2026-12-31 20:00"
            )
            return
        normalized = _fmt_ts(ts)
        self._set_cfg("registration_deadline", normalized)
        if ts <= int(time.time()):
            yield event.plain_result(
                f"报名截止时间已设置为 {normalized}，该时间已过，报名立即截止"
            )
        else:
            yield event.plain_result(f"报名截止时间已设置为 {normalized}")

    @staticmethod
    def _parse_group_ids(text: str) -> tuple[list[str], list[str]]:
        """解析群号列表，返回 (合法群号, 非法片段)。"""
        valid: list[str] = []
        invalid: list[str] = []
        for part in re.split(r"[,\s，、;；]+", text.strip()):
            if not part:
                continue
            if part.isdigit():
                if part not in valid:
                    valid.append(part)
            else:
                invalid.append(part)
        return valid, invalid

    @filter.command("允许报名的群", alias={"报名群列表", "查看报名群"})
    async def list_allowed_groups(self, event: AstrMessageEvent):
        """管理员：查看允许报名的群"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可查看")
            return
        yield event.plain_result(
            f"允许报名的群：{self._fmt_allowed_groups()}\n"
            "添加本群：/添加报名群；添加指定群：/添加报名群 <群号>；"
            "整体设置：/设置允许报名的群 <群号1> <群号2>；"
            "恢复全部群可报名：/设置允许报名的群 全部"
        )

    @filter.command("添加报名群")
    async def add_allowed_group(self, event: AstrMessageEvent):
        """管理员：添加允许报名的群，不带群号则添加当前群"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可设置允许报名的群")
            return
        text = self._rest_text(event)
        if text:
            valid, invalid = self._parse_group_ids(text)
            if invalid or not valid:
                yield event.plain_result(
                    f"群号应为纯数字：{'、'.join(invalid) or text}"
                )
                return
            targets = valid
        elif event.get_group_id():
            targets = [str(event.get_group_id())]
        else:
            yield event.plain_result("请在群内发送，或指定群号：/添加报名群 <群号>")
            return
        groups = self._allowed_groups()
        was_all = not groups
        added = [g for g in targets if g not in groups]
        groups.extend(added)
        self._set_cfg("allowed_groups", groups)
        if not added:
            yield event.plain_result(
                f"{'、'.join(targets)} 已在允许列表中\n"
                f"允许报名的群：{self._fmt_allowed_groups()}"
            )
            return
        note = "（此前为全部群可报名，现起仅以下群可报名）" if was_all else ""
        yield event.plain_result(
            f"已添加 {'、'.join(added)}{note}\n"
            f"允许报名的群：{self._fmt_allowed_groups()}"
        )

    @filter.command("删除报名群", alias={"移除报名群"})
    async def remove_allowed_group(self, event: AstrMessageEvent):
        """管理员：删除允许报名的群，不带群号则删除当前群"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可设置允许报名的群")
            return
        text = self._rest_text(event)
        if text:
            valid, invalid = self._parse_group_ids(text)
            if invalid or not valid:
                yield event.plain_result(
                    f"群号应为纯数字：{'、'.join(invalid) or text}"
                )
                return
            targets = valid
        elif event.get_group_id():
            targets = [str(event.get_group_id())]
        else:
            yield event.plain_result("请在群内发送，或指定群号：/删除报名群 <群号>")
            return
        groups = self._allowed_groups()
        if not groups:
            yield event.plain_result(
                "当前为全部群可报名，没有可删除的群；"
                "如需只允许部分群，先用 /添加报名群 添加"
            )
            return
        removed = [g for g in targets if g in groups]
        groups = [g for g in groups if g not in targets]
        self._set_cfg("allowed_groups", groups)
        if not removed:
            yield event.plain_result(
                f"{'、'.join(targets)} 不在允许列表中\n"
                f"允许报名的群：{self._fmt_allowed_groups()}"
            )
            return
        note = "（列表已空，恢复为全部群可报名）" if not groups else ""
        yield event.plain_result(
            f"已删除 {'、'.join(removed)}{note}\n"
            f"允许报名的群：{self._fmt_allowed_groups()}"
        )

    @filter.command("设置允许报名的群")
    async def set_allowed_groups(self, event: AstrMessageEvent):
        """管理员：整体设置允许报名的群，如 /设置允许报名的群 123456 789012；填「全部」恢复全部群"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可设置允许报名的群")
            return
        text = self._rest_text(event)
        if not text:
            yield event.plain_result(
                f"允许报名的群：{self._fmt_allowed_groups()}\n"
                "用法：/设置允许报名的群 <群号1> <群号2>，"
                "/设置允许报名的群 全部 恢复全部群可报名"
            )
            return
        if text in ("全部", "无", "all"):
            self._set_cfg("allowed_groups", [])
            yield event.plain_result("已恢复为全部群可报名")
            return
        valid, invalid = self._parse_group_ids(text)
        if invalid or not valid:
            yield event.plain_result(f"群号应为纯数字：{'、'.join(invalid) or text}")
            return
        self._set_cfg("allowed_groups", valid)
        yield event.plain_result(f"允许报名的群已设置为：{'、'.join(valid)}")

    @filter.command("设置最低群等级")
    async def set_min_level(self, event: AstrMessageEvent):
        """管理员：设置最低群等级，0 为不限制"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可设置")
            return
        value = _to_int(self._rest_text(event), -1)
        if value < 0:
            yield event.plain_result("用法：/设置最低群等级 <等级，0 为不限制>")
            return
        self._set_cfg("min_group_level", value)
        yield event.plain_result(
            "已取消群等级限制" if value == 0 else f"最低群等级已设置为 {value} 级"
        )

    @filter.command("设置最少入群天数")
    async def set_min_join_days(self, event: AstrMessageEvent):
        """管理员：设置最少入群天数，0 为不限制"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可设置")
            return
        value = _to_int(self._rest_text(event), -1)
        if value < 0:
            yield event.plain_result("用法：/设置最少入群天数 <天数，0 为不限制>")
            return
        self._set_cfg("min_join_days", value)
        yield event.plain_result(
            "已取消入群天数限制" if value == 0 else f"最少入群天数已设置为 {value} 天"
        )

    @filter.command("设置入群截止日期")
    async def set_join_before(self, event: AstrMessageEvent):
        """管理员：仅允许该日期及之前入群的成员报名，如 2026-01-01；填「无」取消"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可设置")
            return
        value = self._rest_text(event)
        if value in ("无", "取消", "none", ""):
            self._set_cfg("join_before_date", "")
            yield event.plain_result("已取消入群截止日期限制")
            return
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            yield event.plain_result(
                "日期格式应为 YYYY-MM-DD，如 /设置入群截止日期 2026-01-01"
            )
            return
        self._set_cfg("join_before_date", value)
        yield event.plain_result(f"仅允许 {value} 及之前入群的成员报名")

    @filter.command("报名名单")
    async def list_registrations(self, event: AstrMessageEvent):
        """管理员：查看报名名单"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可查看报名名单")
            return
        users = self._sorted_users()
        if not users:
            yield event.plain_result(f"「{self.purpose}」暂无报名")
            return
        lines = [f"「{self.purpose}」已报名 {len(users)} 人："]
        for i, u in enumerate(users[:50], 1):
            name = u.get("card") or u.get("nickname") or ""
            lines.append(
                f"{i}. {name}（{u.get('qq')}）群等级 {u.get('group_level')}，"
                f"{_fmt_ts(u.get('registered_at', 0))} 报名"
            )
        if len(users) > 50:
            lines.append(f"……其余 {len(users) - 50} 人请通过 API 查询")
        yield event.plain_result("\n".join(lines))

    @filter.command("删除报名")
    async def remove_registration(self, event: AstrMessageEvent):
        """管理员：删除指定 QQ 的报名，如 /删除报名 123456"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可删除报名")
            return
        qq = self._rest_text(event).strip()
        async with self._lock:
            rec = self.registrations.pop(qq, None)
            if rec is not None:
                self._save_locked()
        yield event.plain_result(
            f"已删除 {qq} 的报名" if rec else f"{qq} 不在报名名单中"
        )

    @filter.command("清空报名")
    async def clear_registrations(self, event: AstrMessageEvent):
        """管理员：清空全部报名（需 /清空报名 确认）"""
        if not await self._require_admin(event):
            yield event.plain_result("仅管理员可清空报名")
            return
        if self._rest_text(event) != "确认":
            yield event.plain_result(
                f"将清空「{self.purpose}」全部 {len(self.registrations)} 条报名，"
                "确认请发送：/清空报名 确认"
            )
            return
        async with self._lock:
            count = len(self.registrations)
            self.registrations.clear()
            self._save_locked()
        yield event.plain_result(f"已清空 {count} 条报名记录")

    # ------------------------------------------------------------------- API
    def _sorted_users(self, group_id: str | None = None) -> list[dict[str, Any]]:
        users = list(self.registrations.values())
        if group_id:
            users = [u for u in users if str(u.get("group_id")) == str(group_id)]
        users.sort(key=lambda u: _to_int(u.get("registered_at")))
        now = int(time.time())
        result = []
        for u in users:
            item = dict(u)
            join_time = _to_int(item.get("join_time"))
            item["join_days"] = (now - join_time) // 86400 if join_time else None
            result.append(item)
        return result

    def _payload(
        self,
        group_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        users = self._sorted_users(group_id)
        total = len(users)
        if offset:
            users = users[offset:]
        if limit is not None and limit >= 0:
            users = users[:limit]
        deadline = self._deadline_ts()
        return {
            "purpose": self.purpose,
            "registration_open": self._is_open(),
            "registration_deadline": _iso(deadline),
            "registration_deadline_ts": deadline or None,
            "allowed_groups": self._allowed_groups(),
            "total": total,
            "count": len(users),
            "users": users,
        }

    def _register_dashboard_api(self) -> None:
        """注册到 AstrBot Dashboard（需登录 Dashboard 才能访问）。"""
        register = getattr(self.context, "register_web_api", None)
        if not callable(register) or json_response is None:
            return
        try:
            register(
                f"/{PLUGIN_NAME}/registrations",
                self._dashboard_registrations,
                ["GET"],
                "查询全部报名用户信息",
            )
        except Exception as e:
            logger.warning(f"[{PLUGIN_NAME}] 注册 Dashboard API 失败: {e}")

    async def _dashboard_registrations(self):
        group_id = None
        if request is not None:
            try:
                group_id = request.query.get("group_id")
            except Exception:
                group_id = None
        payload = self._payload(group_id=group_id)
        return json_response(payload) if json_response else payload

    def _api_authorized(self, headers: Any) -> bool:
        token = str(self._cfg("api_token") or "").strip()
        if not token:
            return True  # 无 token 时仅允许绑定本机，见 _start_external_api
        auth = str(headers.get("Authorization", ""))
        provided = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        provided = provided or str(headers.get("X-API-Token", "")).strip()
        return hmac.compare_digest(provided, token)

    async def _start_external_api(self) -> None:
        """独立对外 HTTP API（aiohttp），供外部系统查询报名名单。"""
        if not bool(self._cfg("api_enabled")):
            logger.info(f"[{PLUGIN_NAME}] 对外 API 已禁用")
            return
        host = str(self._cfg("api_host") or "127.0.0.1").strip()
        port = _to_int(self._cfg("api_port"), 8765)
        token = str(self._cfg("api_token") or "").strip()
        if host not in ("127.0.0.1", "localhost", "::1") and not token:
            logger.error(
                f"[{PLUGIN_NAME}] api_host={host} 为对外监听但未设置 api_token，"
                "为避免名单被任意查询，对外 API 未启动；请在插件配置中设置 api_token"
            )
            return
        try:
            from aiohttp import web
        except ImportError:
            logger.error(f"[{PLUGIN_NAME}] 缺少 aiohttp 依赖，对外 API 未启动")
            return

        cors_origin = str(self._cfg("api_cors_origin") or "").strip()

        def respond(data: dict[str, Any], status: int = 200):
            resp = web.json_response(data, status=status)
            if cors_origin:
                resp.headers["Access-Control-Allow-Origin"] = cors_origin
                resp.headers["Access-Control-Allow-Headers"] = (
                    "Authorization, X-API-Token, Content-Type"
                )
                resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
            return resp

        async def health(req):
            return respond(
                {
                    "status": "ok",
                    "purpose": self.purpose,
                    "total": len(self.registrations),
                }
            )

        async def registrations(req):
            if not self._api_authorized(req.headers):
                return respond({"error": "unauthorized"}, status=401)
            limit_raw = req.query.get("limit")
            limit = _to_int(limit_raw, -1) if limit_raw is not None else None
            return respond(
                self._payload(
                    group_id=req.query.get("group_id"),
                    limit=None if limit is None or limit < 0 else limit,
                    offset=max(0, _to_int(req.query.get("offset"))),
                )
            )

        async def registration_detail(req):
            if not self._api_authorized(req.headers):
                return respond({"error": "unauthorized"}, status=401)
            qq = req.match_info["qq"]
            for user in self._sorted_users():
                if str(user.get("qq")) == qq:
                    return respond(
                        {
                            "purpose": self.purpose,
                            "total": len(self.registrations),
                            "user": user,
                        }
                    )
            return respond({"error": "not found", "qq": qq}, status=404)

        async def options(req):
            return respond({})

        app = web.Application()
        app.router.add_get("/health", health)
        app.router.add_get("/api/health", health)
        app.router.add_get("/api/registrations", registrations)
        app.router.add_get("/api/registration", registrations)
        app.router.add_get("/registrations", registrations)
        app.router.add_get("/api/registrations/{qq}", registration_detail)
        if cors_origin:
            app.router.add_route("OPTIONS", "/{tail:.*}", options)

        runner = web.AppRunner(app)
        try:
            await runner.setup()
            await web.TCPSite(runner, host, port).start()
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] 对外 API 启动失败 {host}:{port}: {e}")
            await runner.cleanup()
            return
        self._api_runner = runner
        logger.info(
            f"[{PLUGIN_NAME}] 对外 API 已启动 http://{host}:{port}/api/registrations"
            + ("（需 Token）" if token else "（本机无 Token）")
        )

# QQ群报名插件

AstrBot QQ 群报名插件，基于 [astrbot_plugin_simplegrouplottery](https://github.com/Guailoudou/astrbot_plugin_simplegrouplottery) 的思路重写。

- **报名目的管理员自定义**：在插件配置里填，或群内发送 `/设置报名目的 周年庆抽奖报名`
- **报名截止时间**：配置 `registration_deadline`，或群内发送 `/设置报名截止时间 2026-12-31 20:00`，到时自动截止
- **参与门槛**：限制 QQ 群等级（`level`）和入群时间（`join_time`，支持「最少入群天数」与「入群截止日期」两种口径），通过 NapCat（OneBot v11）的 `get_group_member_info` API 实时校验
- **名单收集**：报名成功后记录用户 QQ 号、昵称、群名片、群号、群等级、入群时间、报名时间，持久化到 `data/plugin_data/astrbot_plugin_qqgroupregistration/registrations.json`
- **对外 API**：HTTP 接口查询报名目的、总人数与全部报名用户信息

## 前置条件

- AstrBot `>=4.16,<5`
- QQ 接入使用 OneBot v11（aiocqhttp）适配器，协议端为 NapCat（或其它兼容 OneBot v11 的实现）

## 安装

在 AstrBot WebUI 插件页「从 URL 安装」填入本仓库地址，或手动克隆到 `data/plugins/` 后重载插件：

```bash
cd AstrBot/data/plugins
git clone https://github.com/Guailoudou/astrbot_plugin_qqgroupregistration
```

## 指令

按权限划分的完整指令说明见 [COMMANDS.md](COMMANDS.md)。

群成员：

| 指令 | 说明 |
| --- | --- |
| `/报名`（别名：参加报名、我要报名、register） | 报名，校验群等级 / 入群时间门槛 |
| `/取消报名` | 取消自己的报名 |
| `/报名状态` | 查看自己的报名记录 |
| `/报名信息` | 查看报名目的、门槛与当前人数 |

管理员（AstrBot 管理员，或 QQ 群主 / 群管理员，可在配置中关闭后者）：

| 指令 | 说明 |
| --- | --- |
| `/设置报名目的 <目的>` | 自定义报名目的 |
| `/开启报名` / `/关闭报名` | 开关报名 |
| `/设置报名截止时间 <YYYY-MM-DD HH:MM\|无>` | 设置报名截止时间，只填日期按当天 23:59:59，填「无」取消 |
| `/添加报名群 [群号]` | 添加允许报名的群，不带群号添加当前群 |
| `/删除报名群 [群号]` | 删除允许报名的群，不带群号删除当前群；列表删空恢复全部群可报名 |
| `/设置允许报名的群 <群号1> <群号2>\|全部` | 整体设置允许报名的群，填「全部」恢复全部群可报名 |
| `/允许报名的群` | 查看允许报名的群 |
| `/设置最低群等级 <等级>` | 0 为不限制 |
| `/设置最少入群天数 <天数>` | 0 为不限制 |
| `/设置入群截止日期 <YYYY-MM-DD\|无>` | 仅允许该日期及之前入群者报名 |
| `/报名名单` | 查看名单（最多展示 50 人，完整名单走 API） |
| `/删除报名 <QQ号>` | 删除指定报名 |
| `/清空报名 确认` | 清空全部报名 |

## 配置

在 AstrBot WebUI 插件配置中修改（`_conf_schema.json`）：

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `purpose` | 群活动报名 | 报名目的 |
| `registration_open` | `true` | 是否开放报名 |
| `registration_deadline` | `""` | 报名截止时间 `YYYY-MM-DD HH:MM`，留空不限制，到时自动截止 |
| `allowed_groups` | `[]` | 允许报名的群号列表，留空为全部群；管理员也可发送 `/添加报名群` 等指令修改 |
| `min_group_level` | `0` | 最低群等级，0 不限制 |
| `min_join_days` | `0` | 最少入群天数，0 不限制 |
| `join_before_date` | `""` | 入群截止日期 `YYYY-MM-DD`，留空不限制 |
| `max_participants` | `0` | 人数上限，0 不限制 |
| `allow_group_admins` | `true` | QQ 群主/群管理员可否使用管理指令 |
| `api_enabled` | `true` | 是否启用对外 API |
| `api_host` | `127.0.0.1` | API 监听地址；对外填 `0.0.0.0` |
| `api_port` | `8765` | API 监听端口 |
| `api_token` | `""` | API Token；`api_host` 非本机时**必须设置**，否则 API 不启动 |
| `api_cors_origin` | `""` | CORS 来源，如 `*`，留空不开启 |

## 对外 API

### 查询全部报名

```http
GET /api/registrations
Authorization: Bearer <api_token>
```

也支持 `X-API-Token: <api_token>` 请求头。本机监听且未设置 Token 时可免鉴权。
可选查询参数：`group_id`（按群过滤）、`limit` / `offset`（分页）。

响应：

```json
{
  "purpose": "周年庆抽奖报名",
  "registration_open": true,
  "registration_deadline": "2026-12-31T20:00:00+08:00",
  "registration_deadline_ts": 1798718400,
  "allowed_groups": ["987654321"],
  "total": 2,
  "count": 2,
  "users": [
    {
      "user_id": "123456",
      "qq": "123456",
      "nickname": "小明",
      "card": "群名片",
      "group_id": "987654321",
      "group_level": 12,
      "role": "member",
      "title": "",
      "join_time": 1700000000,
      "join_time_iso": "2023-11-15T06:13:20+08:00",
      "join_days": 765,
      "registered_at": 1766290000,
      "registered_at_iso": "2026-12-21T12:46:40+08:00",
      "purpose": "周年庆抽奖报名"
    }
  ]
}
```

`purpose` 为当前报名目的，`total` 为报名总人数，`users` 为每个报名用户的信息列表（按报名时间排序）。

### 其它接口

| 接口 | 说明 |
| --- | --- |
| `GET /api/registrations/<QQ号>` | 查询单个报名用户，未报名返回 404 |
| `GET /api/health` | 健康检查，返回状态、报名目的与总人数 |

另外插件也向 AstrBot Dashboard 注册了同名 Web API（`GET /api/v1/plugins/extensions/astrbot_plugin_qqgroupregistration/registrations`，需登录 Dashboard），返回结构相同。

## 支持

发 issue。

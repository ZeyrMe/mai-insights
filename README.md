# 麦麦见闻（资讯订阅与群聊总结）

订阅 RSS / Atom 内容与 QQ 观察群话题，后台自动分批整理，支持空闲时主动分享到活跃群聊，以及定时或 /总结 命令输出客观聊天总结。观察群严格静音只采不发，支持群聊/私聊目标、白名单与 WebUI 管理。

![Version](https://img.shields.io/badge/version-0.4.0-brightgreen)
![MaiBot](https://img.shields.io/badge/MaiBot-1.4.8%2B-2f81f7)
![SDK](https://img.shields.io/badge/SDK-2.23.0-0e8a16)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776ab)
![Standalone](https://img.shields.io/badge/独立运行-支持-blue)
![License](https://img.shields.io/badge/License-MIT-lightgrey)

| 项目 | 说明 |
|---|---|
| 当前版本 | `0.4.0` |
| 兼容范围 | MaiBot `1.4.8+` / SDK `2.23.0` |
| 额外依赖 | `feedparser`、`httpx` |
| 问题反馈 | [GitHub Issues](https://github.com/ZeyrMe/mai-insights/issues) |

## 功能介绍

- **标签化订阅分发**：RSS / Atom 订阅源与观察群分别标注主题标签，接收目标按标签与排除规则独立隔离，工具查询与主动分享遵守同一份权限边界。
- **节制采集与时间窗口**：默认每 20 分钟按条件缓存（`ETag / 304`）检查更新并支持备用镜像自动切换；按最近 24 小时收录新鲜内容、保留 3 天历史记录，跨过零点仍保持连贯不断档。
- **按来源整理**时，观察群消息保留宿主传入的原始发送时间，兼容字符串形式的 Unix 时间戳。采集和去重不消耗模型额度。积累新内容后分批汇总，产出总览和 0~3 条精选见闻。模型返回格式异常或宿主通信失败时，单独为受影响的来源保留材料并退避重试，其余来源继续整理。
- **分享、总结与观察群静音分离**：`insight` 模式按会话人设分享见闻；`digest` 与 `/总结` 保持客观条理；观察群即使单独安装本插件也会自动静音，仅在装有 `mai-day` 时统一交由作息管理。

## 效果示例

- **空闲话题分享**：后台定时从订阅的 RSS 源与观察群整理出当日精选；在群聊空闲且近期有人活跃时，挑 1 条用平时人设聊起。
- **客观聊天总结**：管理员发送 `/总结 群内` 或到整点向 `digest` 目标推送时，直接输出条理清晰的当天要点列表，不混入闲聊语气或日常记忆。

## 如何使用

1. **安装插件**（通过插件市场安装时会自动安装依赖；手动克隆需确认宿主的 Python 环境已安装 `feedparser` 和 `httpx`）：
   ```bash
   cd /path/to/MaiBot/plugins
   git clone https://github.com/ZeyrMe/mai-insights.git
   ```
2. 重启后打开 **麦麦见闻** 配置页，在 **RSS 订阅源** 或 **观察群来源** 中添加信息来源并打上主题标签（如 `tech`、`acg`）。
3. 在 **订阅目标** 中填写接收群号（私聊写 `private:QQ号`）、订阅标签与模式（`insight` / `digest` / `both`）；之后可在顶部点击 **立即采集全部来源** 与 **立即整理汇总** 查看效果。

## 使用前注意

- **开源默认零外发**：未填写 `targets` 时不会向任何群或私聊发消息；私聊必须显式写为 `private:QQ号`。
- **观察群与命令权限**：纳入 `observe_groups` 的群不会主动发言，也不响应原地发送 `/总结`（可在私聊或普通群用 `/总结 群内 <群号>` 远程查看）。`admins` 留空时默认继承 `mai-circle` 的管理员名单；若两处都未填写，聊天中的 `/总结` 命令无法执行。
- **搭配建议**：同时安装 `better-search` 时可自动补全短摘要的原文正文；同时安装 `mai-day` 时主动分享会等待作息空闲窗口才发出。
- **定时总结补发**按计划日期、小时和目标记录成功回执。一个目标失败时，其他目标继续发送。单个时段的同一目标最多尝试 5 次，依次等待 1、2、4、8 分钟，同一进程会复用已生成的草稿。跨午夜补发时，群聊记录仍从原计划日期的零点开始，资料截止到原计划小时结束。修改目标或订阅配置会清除旧草稿。
- **主动分享与结算**按目标独立退避，单个目标当天连续失败 5 次后暂停到次日。`mark_shared` 收到的外部成功回执也计入目标冷却及当日上限，重复回执不重复计数。尚未识别目标的回执暂按 `stream_id` 记账，实际发送前同时核对此项预算。已送达但尚未完成作息结算或生活动态回写的记录单独重试，最多保留 512 条，每条 24 小时内最多尝试 8 次。发送超时且宿主没有返回回执时，后续重试可能重复送达。
- **模型超时**由 `generation_timeout_seconds` 控制，默认 45 秒。主动分享生成文案时也会把该时限传给宿主。
- **生活台与作息联动**在 MaiBot 1.4.8 上需要套件的 `tools/patch_host_linkage.py` 宿主补丁，以便生活台读取私有面板接口并让服务输出携带单次授权。面板展示累计分享及定时总结失败次数、待结算数量和频率协调错误。原始群聊记录与配置不会作为诊断信息发送给模型。

<details>
<summary>config.toml 配置示例</summary>

```toml
enabled = true

[[feeds]]
id = "tech_news"
url = "https://example.com/tech/rss.xml"
tags = ["tech"]

[[observe_groups]]
group = "111222333"
tags = ["gossip"]

[[targets]]
chat = "999888777"
subscribe = ["tech", "gossip"]
mode = "both"

[[admins]]
platform = "qq"
user_id = "987654"
```

</details>

## 配置说明

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `feeds` | `[]` | RSS / Atom 订阅源配置；每条可直接填写 `mirrors` 备用镜像、密钥与请求头 |
| `observe_groups` | `[]` | 只采集话题、绝不发言的观察群列表（自动跳过已知其他 Bot 消息） |
| `targets` | `[]` | 接收推送的目标群或显式私聊配置，支持按标签订阅与排除来源 |
| `collect_interval_minutes` | `20` | 高级设置：RSS 自动轮询间隔（分钟），支持 `ETag / 304` 跳过未更新源 |
| `freshness_hours` / `retention_hours` | `24` / `72` | 高级设置：内容收录新鲜度窗口与历史/去重保留小时数（默认保留 3 天） |
| `digest_interval_minutes` | `180` | 高级设置：有新内容时执行一次整批汇总的间隔分钟数 |
| `max_insights_per_digest` | `3` | 高级设置：每次整批整理最多选出几条用于空闲分享 |
| `share_quiet_minutes` | `8` | 目标最近仍有人活跃，但距最后一条真人消息至少安静 8 分钟才分享 |
| `share_cooldown_minutes` | `150` | 同一目标两次见闻分享间隔分钟数，搭配作息插件也仍然生效 |
| `max_shares_per_day` | `3` | 每目标每自然日主动见闻上限，成功送达后计数，不含早晚日报 |
| `summary_hours` | `[]` | 高级设置：每日定时向 `digest`/`both` 目标发送总结的整点小时（0-23） |
| `summary_max_delay_minutes` | `120` | 从原计划整点起算的补发时限，范围 1–720 分钟。设为 60 即只在原定小时内发送 |
| `max_enrich_per_digest` | `3` | 高级设置：整理前最多调用 `better-search` 抓取几条链接原文 |
| `network` | 跟随系统代理 | 高级设置：配置代理模式（`env` / `direct` / `proxy_url`）、总超时与请求标识 |

## 命令与工具

| 类别 | 名称 / 格式 | 说明 |
|---|---|---|
| 管理命令 | `/总结` 或 `/总结 全部` | 输出今日已整理的全部来源总览（需管理员，观察群禁发） |
| 管理命令 | `/总结 全网` | 仅汇总今日来自 RSS 订阅源的内容 |
| 管理命令 | `/总结 群内 [群号]` | 拉取当前群（或私聊中指定群号）今日聊天记录做要点总结 |
| 对话工具 | `query_today_insights(topic="")` | 查询今天已整理的资讯与群话题，也用于追问刚分享消息的细节与出处 |
| WebUI 控件 | `立即采集全部来源` / `立即整理汇总` / `清空今日分享冷却` | 手动触发拉取、汇总并查看各订阅源健康状态 |

<details>
<summary>开发与自检</summary>

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r .github/requirements-ci.txt
.venv/bin/python scripts/check.py
```

</details>

## 联动与同系列插件

本插件可单独使用；与同系列插件一起安装时会自动联动：

- **搭配 `mai-day`**：主动分享仅在非睡眠的 `open` 空闲时段且目标群近期有人活跃时申请发送，确认送达后自动把分享内容记入当天生活动态；睡着期间也能安全发出 `/总结` 与定时总结。
- **搭配 `better-search`**：优先读取订阅源自带正文；仅在摘要过短时调用本接口补充抓取有限条数链接的原文，未安装或抓取失败时自动退回原带摘要。
- **搭配 `mai-circle`**：观察群采集时自动跳过已知其他 Bot 的消息；生效范围支持 `@set:` / `@tag:`，未单独配置 `admins` 时继承 `mai-circle` 管理员名单。

同系列插件：

- [麦设（麦麦人设扩展）](https://github.com/ZeyrMe/mai-profile) — 分栏/正文双模式人设与追问松口控制
- [群关系（麦麦人物标识与好感度）](https://github.com/ZeyrMe/mai-circle) — 人物标签、动态好感度与公共集合
- [麦记（麦麦日历与待办提醒）](https://github.com/ZeyrMe/mai-calendar) — 节假日调休自动同步、农历节气与待办提醒
- [更好的麦麦联网搜索](https://github.com/ZeyrMe/better-search) — 免配置开箱可用的多源联网搜索与正文抓取
- [麦麦见闻（资讯订阅与群聊总结）](https://github.com/ZeyrMe/mai-insights) — RSS 与观察群订阅、空闲分享与客观总结
- [麦的一天（麦麦生活日程）](https://github.com/ZeyrMe/mai-day) — 日常作息模板、夜间安静与睡醒消息回顾

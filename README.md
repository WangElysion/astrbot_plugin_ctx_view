<div align="center">
  <img src="./logo.png" alt="大肥鱼账本 Logo" width="128" />
  <h1>大肥鱼账本 · astrbot_plugin_ctx_view</h1>
  <p><strong>AstrBot 4.30+ 上下文用量、缓存命中率与 API 费用可视化账本（v1.4.0）</strong></p>
  <p>纯标准库只读 <code>data_v4.db</code> · 聊天命令 + Web 侧边栏面板 + 可独立复用的统计模块</p>
</div>

---

## 核心功能与改进亮点

一套数据，三种入口：

1. **Web 侧边栏面板**：AstrBot 面板左侧 **「扩展功能 → 大肥鱼账本」**（路由 `/plugin-view/astrbot_plugin_ctx_view/context`），主题色自动跟随 AstrBot 亮色 / 暗色模式。
   - **顶部概览**：五块核心卡片展示 **今日 / 本周（自然周，周一至今）/ 本月 / 累计** 花费，以及 **全局缓存命中率**（附缓存命中与谷时折扣省下金额）。
   - **峰谷状态胶囊与口径切换**：独立常驻顶栏，实时显示当前处于谷时还是峰时及距离下次切换的倒计时；支持全局一键切换 **「官方峰谷」/「原价上限」**，会话页与统计页即时联动重算。
   - **可选预算条**：配置日预算或月预算后自动显示进度条，超过 80% 变黄、100% 变红并显示剩余额度。
   - **会话标签**：左栏列出所有会话（按最近活动排序，支持搜索、查看会话累计花费与命中率）；右侧展示上下文 token 与上限占比、缓存命中比例条、这一次花费及最近 10 次请求明细。
   - **统计标签**：默认按 **今天（24 小时）** 展示费用趋势，支持一键切换 **今天 / 昨天 / 近 7 天 / 近 14 天 / 近 30 天**，或通过 **日历选择器** 自定义起止日期；支持切换花费 / 请求数 / 上下文指标，多日模式下点击柱状图可下钻查看当日详情；附模型 / 调用来源（主对话 vs 各插件） / 渠道拆分、24 小时峰谷时段分布、最近 12 条非 `completed` 请求（含平均 / P50 / P95 延迟）、一键导出 CSV 以及 15 秒可选自动刷新。
2. **聊天命令**：`/上下文`、`/上下文今日`、`/上下文统计`、`/上下文全部`、`/上下文帮助`，纯文本输出，QQ 端展示不走样；命令 `yield` 回复后自动调用 `event.stop_event()` 阻断事件继续传播，避免误触发大模型回复或语音合成插件。
3. **纯标准库脚本复用**：`ctx_core.py` 与 `ctx_stats.py` 不依赖 `astrbot`，可直接 `import` 用于离线分析或自定义脚本。

---

## 聊天命令

| 命令 | 别名 | 作用 |
| --- | --- | --- |
| `/上下文` | `看上下文`、`ctx`、`上下文长度` | 当前会话上下文明细 + 今日/本周/本月/累计汇总 |
| `/上下文今日` | `ctx今日` | 今天一共花了多少、发了几个请求 |
| `/上下文统计` | `上下文花费`、`ctxstats` | 最近 `stats_days` 天（默认 14）的汇总、模型分布与延迟 |
| `/上下文全部` | `全部上下文`、`所有上下文`、`ctxall` | 列出所有会话（按最近活动排序） |
| `/上下文帮助` | `ctxhelp` | 查看命令用法说明 |

输出示例：

```text
【上下文】私聊 123456789
更新 11-23 12:48 · 294 条消息
上次请求：上下文 62,691 + 输出 175 = 62,866 token
缓存命中 60,416（96.4%），未命中 2,275
这一次 ¥0.0084 · 全未命中约 ¥0.127 · 上限 1,000,000，用了 6.3%

最近 3 次
12:48  上下文 62,691  命中 96.4%  输出 175  ¥0.0084

今日 ¥0.576（28 次） · 本周 ¥15.01 · 本月 ¥67.95 · 累计 ¥108.26
```

---

## 统计口径与峰谷计价

- **上下文 token**：取该会话最新一条请求记录的 `token_input_other + token_input_cached`（AstrBot 4.30.2 起优先读 `chat_request_stats`，兼容历史 `provider_stats`），反映模型最近一次实际看到的上下文大小。
- **消息条数**：取最近一次 `context.rebased` 快照长度加上后续 `message.appended` 事件数；无请求记录的旧会话按 payload 字符数估算（`字符数 // 2`，界面标注 `≈`）。
- **单次花费**：`(未命中 × price_miss + 命中 × price_hit + 输出 × price_out) × 峰谷系数`。
- **缓存省下**：把命中的 token 按未命中单价重算后的差额，仅用于展示节省效果。
- **统计窗口与时区**：库内 UTC 时间按本机时区换算后分桶；**本周**按自然周（周一 00:00 至今），**本月**按自然月（1 日 00:00 至今）。
- **官方峰谷 vs 原价上限**：
  - 默认走 **官方 API 口径**（`billing_mode = official`）：东八区周一至周五（不含法定节假日）`09:00–12:00`、`14:00–18:00` 为峰时（原价），其余时段（午休、夜间、周末及法定节假日全天）乘 `offpeak_discount`（默认 `0.5`，即五折）。
  - 顶栏可随时切到 **「原价上限」**（`list`）不套折扣估算上限，两个口径的差额即谷时折扣节省金额。
- 费用均为按 token 单价估算，不含平台赠送、余额抵扣或特殊计费，实际扣费请以服务商账单为准。

---

## 安装

### 方式一：上传 `.zip` 安装包（推荐）

在 AstrBot 面板进入 **「插件 → 安装插件 → 上传文件」**，选择打包好的 `astrbot_plugin_ctx_view-v1.4.0.zip` 上传即可；面板会自动识别顶层目录并加载。

### 方式二：Git 克隆 / 手动拷贝

```bash
git clone https://github.com/kkbeee/astrbot_plugin_ctx_view.git
```

将 `astrbot_plugin_ctx_view` 完整目录放到 AstrBot 的插件目录下：

```text
<AstrBot 数据目录>/plugins/astrbot_plugin_ctx_view
```

然后到面板重载插件或重启 AstrBot（AstrBot 4.30 默认未开启文件热重载，修改插件文件后需手动重载一次）。

---

## 配置项

在 AstrBot 面板 **「插件 → 大肥鱼账本 → 配置」** 中可调整全部 19 项配置（对应 `_conf_schema.json`）：

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `db_path` | 空 | `data_v4.db` 路径，留空自动探测 AstrBot 数据目录与 launcher 实例目录 |
| `max_context_tokens` | `1000000` | 模型上下文上限（仅用于计算百分比，填 `0` 不显示） |
| `price_miss` | `2.0` | 未命中输入单价（元 / 百万 token） |
| `price_hit` | `0.04` | 命中输入单价（元 / 百万 token） |
| `price_out` | `8.0` | 输出单价（元 / 百万 token） |
| `model_prices` | 空 | 按模型覆盖单价的 JSON，如 `{"deepseek-reasoner": {"miss": 4, "hit": 0.04, "out": 16}}` |
| `daily_budget` | `0.0` | 日预算（元，填 `0` 不启用） |
| `monthly_budget` | `0.0` | 月预算（元，填 `0` 不启用） |
| `billing_mode` | `official` | 默认计费口径：`official`（官方峰谷价）或 `list`（原价上限） |
| `offpeak_enabled` | `true` | 是否套用官方峰谷折扣 |
| `peak_windows` | `[["09:00","12:00"],["14:00","18:00"]]` | 峰时窗口（东八区，支持 JSON 二维数组或 `09:00-12:00,14:00-18:00`） |
| `peak_weekdays` | `1-5` | 按工作日计价的星期（`1`=周一 … `7`=周日） |
| `peak_holidays` | 空 | 法定节假日（全天谷时），逗号分隔 `YYYY-MM-DD` |
| `peak_workdays` | 空 | 调休上班日（按工作日计价），逗号分隔 `YYYY-MM-DD` |
| `offpeak_discount` | `0.5` | 谷时折扣系数（`0.5` 即五折） |
| `stats_days` | `14` | 统计页与 `/上下文统计` 默认展示天数（1–90） |
| `recent_count` | `3` | 聊天命令里显示最近几次请求 |
| `all_limit` | `15` | `/上下文全部` 最多列出的会话数 |
| `show_model` | `false` | 聊天输出最近请求列表里是否附带模型名 |

---

## 项目结构

```text
astrbot_plugin_ctx_view/
├── .gitignore             # Git 忽略规则（缓存、日志、IDE 配置）
├── LICENSE                # MIT 开源许可证
├── README.md              # 项目说明文档
├── logo.png               # 插件图标（512×512 PNG）
├── metadata.yaml          # 插件元信息与 views 页面声明
├── _conf_schema.json      # 面板配置项 Schema
├── main.py                # 插件入口：聊天命令、配置读取与 Web API 注册
├── ctx_core.py            # 单会话上下文明细收集（纯标准库）
├── ctx_stats.py           # 全局费用聚合与趋势统计（纯标准库）
└── views/
    └── context/
        ├── index.html     # 侧边栏面板页面
        ├── style.css      # 面板样式
        └── app.js         # 面板交互与图表逻辑
```

### 独立脚本调用示例

```python
import ctx_core, ctx_stats

prices = ctx_core.Prices(2.0, 0.04, 8.0)
data = ctx_core.collect(ctx_core.find_db(), prices=prices)
print(data["selected"]["label"], data["selected"]["ctx"])

summary = ctx_stats.compute(ctx_core.find_db(), days=14, prices=prices)
print(summary["today"]["cost"], summary["by_model"])
```

### Web 视图开发接口

前端通过 AstrBot 官方视图桥 `window.AstrBotPluginView` 调只读后端接口：

```js
const bridge = window.AstrBotPluginView;
await bridge.ready();
const data = await bridge.apiGet("overview", { cid, recent: 10 });
const stats = await bridge.apiGet("stats", { days: 14 });
```

后端注册路径：

```python
context.register_web_api("/astrbot_plugin_ctx_view/overview", self.page_overview, ["GET"], "...")
context.register_web_api("/astrbot_plugin_ctx_view/stats", self.page_stats, ["GET"], "...")
```

---

## 已知限制

- 仅读取 AstrBot 4.30+ 的 `data_v4.db`（依赖 `conversations_v3`、`conversation_events`、`provider_stats` / `chat_request_stats`），不支持 4.30 之前的旧数据库结构。
- 只统计写入了请求表的记录；未写入 token 的异常中断请求仅计入失败次数。
- 统计页与命令行均以只读模式访问 SQLite，不修改或写入 AstrBot 数据库。

---

## 更新日志

- **v1.4.0**
  - 插件与面板更名为 **「大肥鱼账本」**，更换全新 `512×512` `logo.png` 图标。
  - 修复「本周花费」统计口径，改为按自然周（周一 00:00 至今）精确累计；同步修复自然月口径与时区换算。
  - 统计页费用趋势默认展示 **今天（24 小时）**，新增 **今天 / 昨天 / 近 7 天 / 近 14 天 / 近 30 天** 一键切换与 **日历自定义起止日期** 查询，支持多日柱状图点击下钻。
  - 顶栏新增独立常驻峰谷状态胶囊与切换倒计时，支持全局「官方峰谷 / 原价上限」口径切换。
  - 修复 `/上下文` 等聊天命令在 `yield` 后未调用 `event.stop_event()` 导致偶发穿透触发模型/语音回复的问题。
  - 重写并脱敏新版 `README.md`。

---

## 许可

本项目基于 **MIT License** 开源，详见 [LICENSE](./LICENSE)。

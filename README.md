# 家庭重要信息预警助手

一个自托管的「家庭重要信息预警」工具：24 小时自动抓取本地政务、气象、疾控、招聘、考试等信息，用大模型（OpenAI 兼容接口）判断**哪些是真正需要你采取行动的信息**，再通过桌面弹窗、Web 看板、Server酱/Webhook/邮件提醒。

默认画像按「上有老、下有小、有车、关注本地民生与考试招聘」的家庭设计，可在设置里改成任意城市、任意关注点。

> 举例：出现流感高发信息时提醒购买儿童剂型退热药和口罩；暴雨/台风预警时提醒开车避开低洼路段、隧道、下穿立交；软考报名窗口即将截止时提醒尽快缴费。

## 特性

- **零第三方依赖**：只用 Python 标准库，`python app/main.py` 直接跑
- **规则引擎兜底**：不填 API Key 也能工作，本地规则评分照样发出气象、考试、招聘、疾控提醒
- **预筛省算力**：先规则打分，低分条目直接归档不调模型；权威官方源低门槛、热搜热榜高门槛
- **每日额度**：`daily_budget` 控制每天送模型的条数，超出部分规则归档，次日恢复
- **语义去重**：最近 30 天意思相近的提醒合并，升级型预警（黄→橙→红）仍会再次提醒
- **静默时段 + 早间简报**：夜间只留高分紧急项，其余汇总到早上
- **夜间暂停判**：模型主机夜间休眠时只抓取不判分，条目留在队列，醒来后分批补跑（见下文）
- **15 个信息源**：气象预警、天气预报、软考、政务公告、人社招聘、人才网、疾控、卫健委、新闻网、搜索引擎线索、微博/热榜

## 快速开始

```bash
git clone <this-repo>
cd personal-alert

# 1. 可选：自定义配置（首次运行会自动生成 config.json）
cp config.example.json config.json
vim config.json          # 填 base_url、api_key、profile、邮件等

# 2. 启动（默认 Web 看板 127.0.0.1:8765）
python app/main.py --no-browser

# 3. 单元测试（不联网）
python -m unittest discover -s tests -v
```

需要 Python 3.8+。启动后浏览器打开 `http://127.0.0.1:8765/`，在「设置」里点「测试模型连接」确认链路。

## 配置说明（`config.example.json`）

| 键 | 说明 |
|---|---|
| `api_key` | 模型接口的 API Key（只存本机 `config.json`，不会外发） |
| `llm.base_url` | OpenAI 兼容接口地址，例如 `http://127.0.0.1:8080/v1` |
| `llm.model` | 模型名，需与服务端一致 |
| `llm.verify_ssl` | 自签证书场景可设 `false` |
| `llm.prescreen_min_level` | 规则分低于此值不送模型（默认 50，设 0 = 全送） |
| `llm.max_per_loop` / `daily_budget` | 每轮最多分析条数 / 每天最多送模型条数 |
| `profile` | 家庭画像：所在地区、家庭成员、关注点，直接影响评分与行动建议 |
| `thresholds` | 提醒阈值（默认 60）、静默时段、静默例外分数、早间简报时间 |
| `schedule.poll_minutes` | 抓取轮询间隔（默认 10 分钟） |
| `schedule.pause_analyze_start` / `pause_analyze_end` | 夜间暂停判窗口，如 `23:00`–`08:10`；窗口内只抓取不调模型，条目保持待分析 |
| `filters.max_age_days` | 只保留最近 N 天发布的信息 |
| `sources` / `search_queries` | 各信息源开关与间隔、搜索关键词列表 |
| `notify` | 弹窗/提示音/Server酱/Webhook/邮件（含 4 小时汇总） |
| `web` | 看板监听地址与端口（默认只监听 127.0.0.1） |

## 打分与提醒逻辑

- 提示词包含家庭画像、0–100 评分标准、分类与「行动建议」要求，模型返回 JSON：
  `{items:[{id, level, category, title, why, actions[], urgency, deadline}]}`
- 容错：模型输出带 markdown、多余文字、漏项都能解析；漏项/失败用规则结果兜底
- **关闭思考**：混合推理模型会先输出 `reasoning_content` 吃掉 `max_tokens`，默认用
  `chat_template_kwargs: {"enable_thinking": false}` 关闭；服务端不支持时自动去掉重试
- 阈值 90+ / 75–89 / 60–74 依次对应「立即处理 / 今天内处理 / 近期留意」
- 同一来源同一分类 3 小时内不重复弹窗；内容按 `url/内容hash` 去重，数据库保留 30 天
- 单轮最多 5 个弹窗，避免轰炸

## 夜间暂停判（模型主机按需休眠）

如果模型跑在另一台会定时休眠的机器上，夜间调模型必然失败。**失败即用规则分归档**会让条目永久降级，醒来也补不回来。因此提供窗口式闸门：

- 在 `pause_analyze_start`–`pause_analyze_end` 内：抓取照常入库，完全不调模型，条目保持 `new`
- 窗口结束后：下一轮开始分批送模型（每轮受 `max_per_loop` 限制），日志出现 `模型分析成功：N 条`
- 窗口建议比模型主机唤醒时间晚 5–10 分钟，留出模型冷启动时间

## 信息源

| 源 | 内容 |
|---|---|
| `nmc_alarm` | 中央气象台气象灾害预警（按本地台站过滤，最快 5 分钟一次） |
| `nmc_weather` | 中央气象台本地县预报（3 天概览 + 7 天风险单列） |
| `openmeteo` | Open-Meteo 数值预报（备用交叉验证，默认关闭） |
| `ruankao` / `ruankao_signup` | 软考官网公告与考试安排、浙江考区报名窗口状态 |
| `deqing_gov` / `huzhou_gov` | 县/市政府公告公示（宽进，交给评分与模型判断） |
| `huzhou_hrss` / `hzhr` | 事业单位考录、人才网招聘公告 |
| `chinacdc` / `wjw_hz` | 疾控健康提示、卫健委疫苗/门诊/停诊通知 |
| `dqnews` | 本地新闻网 |
| `bing_search` | Bing 搜索 RSS，关键词轮换 |
| `weibo_hot` / `hot_boards` | 微博热搜、百度/头条/抖音热榜（只保留强主题线索） |

源名与站点地址写在 `app/sources.py`，换城市时改这里和 `search_queries` 即可。某个源失败只记录错误，不影响其他源。

## 目录结构

```
personal-alert/
├─ app/
│  ├─ main.py              入口（Web 服务 + 调度线程）
│  ├─ config.py            配置默认值/合并/脱敏
│  ├─ db.py                SQLite 存储
│  ├─ http_client.py       统一抓取（curl 优先，urllib 兜底，自动处理编码与重试）
│  ├─ rules.py             规则引擎（气象/预警/关键词评分 + 行动建议模板）
│  ├─ llm.py               模型调用与提示词
│  ├─ sources.py           15 个信息源适配器
│  ├─ notify.py / popup.py 通知渠道与桌面弹窗
│  ├─ scheduler.py         值守调度、冷却去重、简报、夜间暂停判
│  ├─ web.py               本地 Web API
│  └─ static/              看板前端
├─ data/
│  ├─ alert.db             运行时生成（条目、提醒、日历、通知日志）
│  └─ history/             历史数据导出（见下）
├─ config.example.json     配置示例
└─ tests/test_core.py      单元测试（不联网）
```

## 历史数据（`data/history/`）

这是本项目实际运行一段时间后导出的脱敏数据集，用于回放、调试与提示词调优：

- `items.jsonl`：抓取到的原始条目（来源、标题、摘要、发布/抓取时间、规则分、状态）
- `alerts.jsonl`：模型/规则产出的提醒（等级、分类、为什么重要、行动建议、紧急度、截止日期、是否已通知/已读/已发邮件、去重标记）

已做的脱敏：邮箱地址、内网 IP 与端口、API Key 一律替换为 `<email-removed>` / `<ip-removed>` / `<key-removed>` 占位符；原始数据库（含通知正文与个人配置）不在仓库内。

## 部署（systemd 示例）

```ini
# /etc/systemd/system/personal-alert.service
[Unit]
Description=Personal alert
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/srv/personal-alert
ExecStart=/usr/bin/python3 /srv/personal-alert/app/main.py --no-browser
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
systemctl enable --now personal-alert
journalctl -u personal-alert -n 100 --no-pager
```

看板默认只监听 `127.0.0.1:8765`，建议用 SSH 端口转发访问（`ssh -L 8765:127.0.0.1:8765 user@host`）。看板**没有登录保护**，不要把端口直接暴露到公网。

## 常见问题

- **HTTP 401/403**：Key 填错或有空格；保存后点「测试模型连接」
- **一直是「规则引擎评分」**：确认「启用模型分析」已勾选；旧条目点「用模型重新分析最近 7 天」
- **HTTP 404**：`base_url` 或模型名与服务端不一致
- **模型超时**：调大 `llm.timeout`（模型冷启动可能 1–2 分钟）
- **收不到邮件**：SMTP 端口/SSL/账号/授权码（不是登录密码）逐一核对；汇总模式下每 4 小时且仅有新重点信息才发
- **某个源报错**：看「系统状态」，政府网站改版或维护只影响该源
- **重置数据**：停服务后删 `data/alert.db` 再启动

## 免责声明

规则引擎与本地大模型自动判断，**结果仅供参考**，不能替代官方预警、医生诊断和官方公告；请以「原文链接」为准。紧急情况请直接拨打 110 / 119 / 120。

## 1.1：个人与家庭生活情报（V2）

默认启用 V2；现有 JSON 配置自动补齐新字段。旧版可以通过配置中的 `policy.enabled=false` 回退（历史数据不删除）。

- **风险、机会、生活体验**：除了风险预警与考试/招聘，主动寻找德清/湖州铁路试乘抢票、亲子体验、节假日公益活动、免费开放、限量预约以及福利申领。可修改 `policy.family_opportunity_queries`（空数组关闭额外搜索词），原来的搜索关键词仍保留。
- **决策替代分数**：ALERT（重要事项）、NOTICE（值得主动提示的可选机会）、TRACK（持续跟踪）、DIGEST（汇总）、VERIFY（等待补证）、IGNORE（归档）。原分数仅用于展示/排序；旧阈值用于 V1。普通科普、热榜、无原文的候选不会因分数高而直接通知。
- **原文核验**：可信公开站点详情页提取限定正文，要求模型给出原文证据、适用性、有效性及具体参加/办理依据；缺失时进入待核实。对可信站点的待核实条目有有限重试。当前为标准库 HTML 解析，不涵盖所有 JS 渲染、PDF 附件及公众号内容。
- **独立事件记忆**：事件主体、地区、场次/周期构成身份，阶段和明确日期/风险等级构成版本。跨来源同版本合并，不再用主题分数相近来合并不同场次；普通重分析不重置已送达标志。启动不再执行旧版广义去重回填。旧提醒仍可在“全部已分析”查看，但 V2 不会自动补发旧版积压。
- **官方结构化预警**：德清本地气象预警及浙江软考官方报名窗口可以不依赖模型处理，包括夜间暂停判期间。普通天气信息放入最新天气简报，高风险预报跟踪；模型预算耗尽保留候选，不再强行规则归档。
- 新配置默认关闭大众热榜/微博；已有配置勾选状态保留，但 V2 不将它们直接推送或消耗常规模型预算。邮件仍按原配置即时/定期汇总，弹窗等渠道保留。

测试（不联网）：`python -m unittest discover -s tests -v`。
历史审计与独立决策原型：`python experiments/v2_eval/baseline.py`，`python -m unittest discover -s experiments/v2_eval -p 'test_*.py' -v`。
当前回归测试包括模拟的铁路试乘票预约，不表示任何实际票源。实际模型判断质量、官网正文可访问性及未采集事项的召回率需要在真实运行环境继续评测。

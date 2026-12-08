# Info Agent：把一条信息流做成能托管的系统

一个可复用的信息采集 / 筛选 / 摘要 / 自动投递流水线。
主题是 AI 行业情报（给 AI 产品、解决方案、应用开发方向的求职者用），但真正可复用的是框架本身：
**换掉信息源、筛选规则、输出字段和投递位置，就是另一个场景的信息 Agent。**

不是「每天看更多信息」，而是「让一组持续产出的来源，变成一份稳定、可追踪、出问题能自己解释的日报」。

---

## 一、它现在长什么样（线上数据，可核对）

| 指标 | 数值 |
|---|---|
| 上线日期 | 2026-09-21 |
| 截止 2026-12-08 | 79 天 |
| 成功产出日报 | **78 天**（缺 2026-12-03） |
| 其中内容为空（只有「无 / 无 / 无」） | **15 天，约 19%** |
| 运行方式 | GitHub Actions，每天 22:00 生成、次日 08:00 投递，不依赖任何一台电脑 |

**那 15 天空日报就是 v0.2 存在的全部理由。** 打开文件只看得到「无」，看不出是群里没人发言、飞书接口 403、还是模型把 token 全烧在思维链上——三种情况的处理方式完全不同，产物却长得一模一样。

## 二、核心链路

```text
信息源 → 采集与标准化 → 时间窗口 + 去重 → LLM 按目标分类摘要 → 固定格式日报 → 飞书多维表格（幂等） → 群消息
```

```mermaid
flowchart LR
    A[飞书群] --> D[采集器]
    B[RSS / Atom] --> D
    C[本地文件 / 表单] --> D
    D --> E[统一数据模型 SourceItem]
    E --> F[时间窗口过滤]
    F --> G[链接与标题去重]
    G --> H[LLM 分类：必读 / 留意 / 忽略]
    H --> I[固定格式日报 ≤500 字]
    I --> J[飞书多维表格<br/>日期+分类+链接 幂等写入]
    I --> K[群机器人消息]
    L[GitHub Actions] -.定时触发.-> H
    H --> M[runs/*.json 体检报告]
    M --> N[usage.log token 记账]
```

## 三、v0.2 改了什么（这次重构的重点）

| 老问题 | v0.1 的行为 | v0.2 的行为 |
|---|---|---|
| 空日报说不清原因 | 各采集器 `except: continue`，静默吞掉 | 四类错误（http/auth/parse/timeout）+ 每个来源一条阶段状态 |
| 单个来源挂了拖垮整次 | 异常一路抛到顶层 | 记下来，其他来源照跑，日报标「降级」 |
| 模型一次失败就整份报废 | `raise ValueError`，当天没有日报 | 有正文就发正文 + 附失败原因；真的没有才用空模板，并写明失败类型 |
| 不知道每天花多少钱 | 没有记录 | 每次调用落一行 JSONL，`usage` 命令按天汇总 |
| 排查靠翻 CI 日志 | 只有 `print` | 分级日志 + `runs/run-<日期>-<模式>.json` 体检报告 |
| 测试只能覆盖纯函数 | 只有单元测试 | 假模型 + 假采集器的**离线端到端测试**（不联网、不花钱） |
| 每天用空日报去撞接口 | 会调用飞书接口 | 空模板直接跳过投递，并把原因写进报告 |

测试数量从 16 个增加到 **41 个**，其中 6 个是跑完整 `run-evening` / `run-morning` 的离线用例。

## 四、运行诊断：让每次运行自己交代

每次运行都会产出一份体检报告 `runs/run-<日期>-<evening|morning>.json`，同时更新 `runs/latest.json`。

### 阶段状态

| 阶段 | 说明 | 可能的状态 |
|---|---|---|
| `collect:local_inbox` | 本地目录 / 表单输入 | ok / empty / error |
| `collect:rss` | RSS、Atom | ok / empty / skipped（未配置）/ degraded / error |
| `collect:feishu_group` | 飞书群消息 | 同上 |
| `dedupe` | 链接 + 标题去重 | ok |
| `generate` | 模型分类摘要 | ok / degraded / empty / error |
| `deliver` | 写入多维表格或发群消息 | ok / empty（空模板跳过）/ error |

### 结论怎么算（`derive_outcome`）

| 结论 | 条件 | 读者看到什么 |
|---|---|---|
| `ok` | 有内容、所有来源正常、模型一次过 | 正常日报，无脚注 |
| `degraded` | 有内容但某来源/格式出问题 | 日报照发，末尾附脚注 |
| `empty` | 一条都没采到，且没有错误 | 空模板 + 「运行状态：无内容」 |
| `failed` | 模型调不通，或采集中有错误且无内容 | 空模板 + 「运行状态：失败」+ 错误类型 |

### 脚注长什么样

只在非 `ok` 时出现，**不是**日报的一部分（写表、字数校验前都会被摘掉）：

```markdown
<!-- ai-job-intel:run-status -->
---
> ⚠️ 运行状态：降级
> 原因：collect:feishu_group（auth_error）：HTTP 403；collect:rss（timeout）：read timed out
> 采集 3 条 → 去重后 3 条；日报 412 字
> 详细记录：runs/run-2026-12-08-evening.json
```

## 五、降级策略（三级）

| 情况 | 处理 | 为什么 |
|---|---|---|
| 某个来源失败，其他来源有内容 | 继续跑，标 `degraded` | 少一个源不等于没有日报 |
| 模型多次返回不合格但已有可用正文（三个标题齐全） | 发这份正文，标 `degraded` | 不完美 > 空白 |
| 模型完全调不通 / 返回连三个标题都没有 | 输出空模板，标 `failed` + 错误类型 | 宁可空，也不能发一段假内容 |
| 日报是空模板 | 早间不调用投递接口 | 不为空内容产生一次接口调用和一堆空记录 |

## 六、用量与成本

每次模型调用追加一行 JSON 到 `usage.log`（字段：时间、请求 ID、请求模型、实际服务模型、prompt / cached / completion / total tokens）。

```powershell
python -m ai_job_intel --config config/config.json usage
# 2026-12-08  调用   2 次  输入   11,204  输出     810  合计   12,014 tokens  单价未配置
```

`llm.prices` 默认留空 —— **单价没填就显示「未配置」，不会编一个看起来合理的金额。** 知道自家账单口径后填进去，报表才显示「约 ¥x」。

## 七、快速开始

```powershell
# 1. 环境（Python 3.10+，无第三方依赖，纯标准库）
py -3.10 -m venv venv
.\venv\Scripts\python.exe -m pip install -e .

# 2. 配置
Copy-Item config\config.example.json config\config.json
notepad config\config.json   # 填 api_key、飞书应用信息

# 3. 跑测试（离线，不联网、不花钱）
$env:PYTHONPATH = "$PWD\src"
py -3.10 -m unittest discover -s tests -v

# 4. 采集 → 生成 → 看体检报告
py -3.10 -m ai_job_intel --config config\config.json run-evening
py -3.10 -m ai_job_intel --config config\config.json status

# 5. 投递
py -3.10 -m ai_job_intel --config config\config.json run-morning
```

## 八、命令

| 命令 | 作用 |
|---|---|
| `collect` | 只采集，把原始数据落到 `data/raw/sources-<日期>.json` |
| `generate [--date]` | 用已落盘的原始数据生成日报（不重新采集） |
| `send [--date]` | 投递指定日期的日报 |
| `run-evening` | 采集 + 生成 + 落体检报告（云端 22:00） |
| `run-morning` | 投递最近一份日报（云端次日 08:00） |
| `status` | 打印最近一次运行的体检报告 |
| `usage` | 按天汇总 token 与费用 |
| `check-llm` / `check-bitable` / `list-feishu-chats` | 连通性自检 |
| `--quiet` / `--log-file` | 静默 / 把过程日志写到文件 |

## 九、目录结构

```text
.
├── .github/workflows/          ai-info-evening.yml（22:00 生成）/ ai-info-morning.yml（08:00 投递）
├── config/                     config.example.json / config.cloud.json / config.json（本地，已忽略）
├── cloud_state/                云端日报（GitHub Actions 提交，公开可查）
├── data/  inbox/  raw/         人工输入 / 采集原始数据
├── outputs/                    本地生成的日报
├── runs/                       每次运行的体检报告（run-*.json + latest.json）
├── scripts/                    Windows 启动与检查脚本
├── src/ai_job_intel/
│   ├── pipeline.py             串流程 + 落体检报告（核心）
│   ├── collectors.py           飞书群 / RSS / 本地输入三个采集器，带 per-source 错误记录
│   ├── digest.py               分类提示词、格式校验、三级降级
│   ├── llm.py                  OpenAI 兼容客户端，错误分类型 + 记 token
│   ├── diagnostics.py          阶段状态、结论判定、脚注渲染
│   ├── usage.py                token 提取 / JSONL 记账 / 按天汇总
│   ├── logging_setup.py        分级日志（控制台 INFO / 文件 DEBUG）
│   ├── feishu.py               飞书鉴权、群读取、消息发送
│   ├── bitable.py              日报解析 + 多维表格幂等写入
│   └── config.py  models.py  cli.py
└── tests/                      41 个用例，含离线端到端
```

## 十、配置要点

| 字段 | 说明 |
|---|---|
| `window_hours` | 每次采集往前追溯多少小时。社群 6–12，日报 24，周报 168 |
| `runs_dir` | 体检报告目录，默认 `runs` |
| `llm.prices` | 单价（元 / 百万 token），留空 = 不估算费用 |
| `llm.max_tokens` | 用推理模型时太小会导致**正文为空**（错误类型 `reasoning_exhausted`） |
| `feishu.delivery` | `message`（群机器人）或 `bitable`（多维表格） |
| `feishu.bitable.fields` | 字段名映射，原表叫什么这里就写什么，不用改代码 |

飞书接入需要的权限：`im:chat:readonly`、`im:message.group_msg`、`im:message:send_as_bot`，多维表格还需要 `bitable:app`、`wiki:node:read`。
密钥只放 GitHub Secrets（`AI_JOB_INTEL_LLM_API_KEY` / `FEISHU_APP_ID` / `FEISHU_APP_SECRET`），`config.json` 在 `.gitignore` 里。

## 十一、故障排查：空日报三层排查法

按顺序看，三步就能定位到层：

1. **看 `runs/latest.json`** —— `stages` 里哪个是 `empty`/`error`。
2. **collect 阶段是 `empty`**：不是代码问题。依次查 `window_hours` 是否太短、群消息类型（`msg_type`）是否被 `_render_feishu_content` 支持、机器人是否还在群里、应用权限是否过期。
3. **generate 阶段是 `error`**：看 `error_kind`。
   - `reasoning_exhausted` → 推理模型把预算烧完了，调大 `max_tokens` 或换非推理模型；
   - `empty_content` → 模型返回空，先看 `data/raw` 有没有落盘（有落盘说明采集没问题）；
   - `http_error` / `auth_error` → 密钥或余额。

| 现象 | 常见原因 | 处理 |
|---|---|---|
| 连续多天空日报 | 采集窗口内确实没新内容 | 放宽 `window_hours`，或确认群还在活跃 |
| 只有某几天空 | 那几天群里没发文章 | 看 `runs/run-*.json` 的 collect 阶段 |
| 模型返回空正文 | `max_tokens` 被 reasoning 吃掉 | 调大或换模型 |
| `91403` / `1063004` | 应用不是表格可编辑协作者 | 在表格里授权 |
| `99991672` | 缺少 API scope | 补权限并重新发布应用 |
| Actions 没跑 | Secrets 缺失或 Actions 关闭 | 检查 Secrets 与仓库设置 |
| 写入失败（只读） | Workflow 权限为只读 | 设为 `Read and write permissions` |

## 十二、设计取舍

| 决定 | 理由 | 代价 |
|---|---|---|
| 纯标准库，无第三方依赖 | clone 下来就能跑，云端装依赖不折腾 | HTTP 超时、重试、解析都得自己写 |
| 每个来源单独记录错误 | 空日报必须能分层定位 | 采集器多了一点状态管理代码 |
| 失败也写出文件（带脚注） | 出问题时有东西可查，而不是「今天什么都没有」 | 日报文件不再是「纯」内容，得靠标记区分 |
| 脚注用 HTML 注释做标记 | 写表和校验能精确摘掉，不影响正文 | 非技术读者可能没注意到这行 |
| 单价默认留空 | 不知道的价格不编 | 想看金额要自己填 |
| `runs/*.json` 进仓库 | 每天的状态可追溯、可统计 | 每天多一个几十 KB 的文件 |
| 测试用假模型 | 不联网、不花钱、秒级 | 测不到真实的模型输出质量（那是 eval 的事） |

## 十三、已知限制

- **数据源以单一群为主**：RSS 需要自己搭，公众号没有稳定接口。
- **没有记忆和多轮**：每天独立生成，不做跨天趋势分析。
- **摘要只看标题和群消息文本**：没有抓正文，长文可能概括得粗。
- **没有 eval 集**：改 prompt 之后质量是否变好，目前靠人看。这是下一步最该补的。
- **没有流式输出、没有并发限流**：单机自用没问题，公网部署前要加。
- **空日报 15 天里有相当一部分是采集窗口内真没内容**：v0.2 让原因可见了，但没有替它变出内容。

## 十四、Roadmap

1. **eval 脚本**：固定 30 条样本 + 分类准确率，作为改 prompt 的回归基线（最优先）。
2. 多源扩展：arXiv、GitHub Trending、中文 RSS。
3. 历史裁剪与跨天趋势（"某个方向连续三天升温"）。
4. 投递层扩展：邮件、企业微信、Slack、Notion。
5. 把工具化：给 Agent 用的一组工具（查群 / 查 RSS / 写表），从「流水线」走向「可被调用的能力」。

## 十五、关于本仓库

这是一个**个人练习 + 真实在用**的项目，从 2026-09-21 起每天在云端跑。
代码由 AI 辅助生成，我负责需求拆解、规则设计、配置与调试、线上问题定位（比如那 15 天空日报）。
所以这个仓库的价值不在「手写了多少行」，而在于**它真的跑在线上，而且它知道自己哪坏了**。

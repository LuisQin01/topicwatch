# TopicWatch

给出一个主题，搜索公开资料、读取正文、筛选并生成有证据的笔记，维护 SQLite + Markdown 本地资料库。单用户、本地 Web 界面，支持手动与定时增量更新、资料导入和全文查询。

Agentware 2026 · **Research & Study** · MIT。项目仓库：[LuisQin01/topicwatch](https://github.com/LuisQin01/topicwatch)。P0/P1主体功能已实现，P1软件验收完成；最新本地回归754项通过。模型质量目标尚未全部验收，见 [开发状态](DEVELOPMENT_STATUS.md)、[P1验收](verification/P1_ACCEPTANCE.md) 和 [Trap Pack结果](tests/trap-results/README.md)。演示视频、团队注册及正式赛事提交尚待完成。

**真实搜索→正文读取→模型笔记→本地归档已跑通**：本机使用已配置的模型和 Tavily，归档了 OpenAI 的 SWE-bench Verified 说明与 SWE-bench 原论文，各有8条定位证据。报告见 [live-smoke.json](verification/live-smoke.json)。这证明一次完整运行成功，尚不代表相关性、摘要语义或抗注入质量达标。fixture 仍为独立的合成软件测试。详见 [验收记录](verification/ACCEPTANCE.md)。

## 快速运行（无需 API key）

需要 Python 3.11 或 3.12、[uv](https://docs.astral.sh/uv/)。已在 macOS / Python 3.12 验证。运行锁使用 `fcntl`，当前不支持原生 Windows；可使用 Linux/WSL。

```bash
uv sync --locked
uv run topicwatch demo --mode fixture
uv run topicwatch serve --mode fixture --host 127.0.0.1 --port 8765
```

打开 http://127.0.0.1:8765 ，创建主题并点击“开始搜集 / 更新”。`demo` 在同一主题上跑两轮：第一轮新增 2 条，第二轮新增 0 条、重复 3 条。预设一个读取失败和一个不相关材料用于验证局部失败，运行状态为“完成（有警告）”。不要把这些数值解释为模型效果。

默认数据目录为 `~/.local/share/topicwatch`。建议为演示单独设置目录，避免和真实资料混用：

```bash
TOPICWATCH_DATA_DIR=./data/fixture uv run topicwatch serve --mode fixture
```

服务与 CLI 执行器对同一数据目录使用同一个独占运行锁；服务开启时通过 Web 启动任务，或先停止服务再用 CLI。

## 配置真实服务

复制 `.env.example` 为仓库根目录 `.env`，在本地编辑：

```dotenv
TOPICWATCH_MODE=live
TOPICWATCH_DATA_DIR=./data/live
LLM_BASE_URL=https://api.openai.com/v1
LLM_MODEL=your-model-name
LLM_API_KEY=your-model-key
SEARCH_PROVIDER=tavily
SEARCH_API_KEY=your-tavily-key
```

配置文件只从本项目根目录读取，环境变量优先。密钥不要提交到 Git、写入笔记或粘贴到聊天。主题默认使用 Tavily；在主题的“资料库工具”页面可切换为 arXiv、Crossref 或 RSS/Atom，配置按主题保存并在运行开始时拍摄快照。`SEARCH_PROVIDER` 环境标识不承担主题来源切换。

模型服务需提供公共 HTTPS 的 `/chat/completions`、`response_format: {type: json_object}` 与 `max_tokens` 兼容行为。当前不支持本机/内网模型地址，也不继承 HTTP 代理环境。若本机需要代理，可显式设置 `TOPICWATCH_PROXY_URL=http://127.0.0.1:7897`（端口按本机配置）：应用通过固定 HTTPS DoH 校验公网地址，再按数字 IP 连接，保留目标 Host 与 TLS 证书校验。本地代理是显式信任节点，应用无法独立核验代理最终连接的 TCP 对端。具体模型兼容性与服务额度、费用由所选供应商决定。缺少配置会明确失败，不会自动切换为 fixture。

```bash
uv run topicwatch doctor  # 只检查配置完整性，不代表网络与模型执行已通过
uv run topicwatch serve --mode live
# 或先创建主题，复制命令返回的实际主题 ID：
uv run topicwatch topics create --title 'AI Agent 评测' --description '关注可复现的 Agent 评测方法、指标和可靠性实验'
uv run topicwatch topics list
uv run topicwatch run --topic-id YOUR_ACTUAL_TOPIC_ID --mode live
```

## 已实现的工作流

- 主题创建和编辑，运行使用配置快照；一个主题仅允许一个非终态任务。
- 受约束动作：搜索、读取已验证候选、查询资料库、提交笔记草稿、结束。
- 支持公开 HTML、UTF-8 纯文本和文本型 PDF；摘要和事实要点绑定正文段落证据。
- live 笔记归档前另调用模型逐条检查当前引用的支持程度。全部陈述完整支持且限制说明一致才放行；部分支持、格式错误或审查不可用转待确认，取消或预算耗尽保留未批准草稿。审查尝试与动作共用模型调用和时间预算。
- 运行页可展开查看草稿、具体校验字段和逐条审查原因；历史追加保存并导出至 results.json。审查区需点击刷新，旧笔记不会自动补审。fixture 只检查结构，不伪装成模型审查。
- URL 身份、正文精确重复、来源别名、同 URL 内容版本；Markdown 笔记、主题索引、运行简报和 JSON 结果。
- 数据库队列、累计预算、停止、进程中断后的显式恢复、归档意图恢复。
- 中文 Web 页面：运行事件与计数、资料查询、证据与正文版本、简报下载。

## P1 资料库工具

进入主题，点击“资料库工具”（`/topics/<主题ID>/workspace`）：

- **计划与提醒**：设置更新间隔、启用/暂停、可选的首次执行时间，或添加并确认到期提醒。间隔最短15分钟；时间输入按浏览器本地时区转换为UTC保存。服务运行时轮询调度，退出服务或电脑休眠期间不会执行；重启会接续到期计划，但不补跑每个错过的周期。同一主题已有非终态运行时跳过当前周期；中断运行仍须手动恢复。提醒仅显示在应用中，没有系统推送或邮件。
- **正式导入**：选择阅读清单（JSON、文本或Markdown链接）、Markdown、文本型PDF，先预览再提交。新上传原始字节与解析预览一同持久保存，可从近期导入下载原件；旧版本未保存的原件无法从解析文本还原。上传不会直接入库；live模式通过模型筛选和引用审查后归档，失败草稿及历史保留。重复提交同一导入预览返回同一次运行。PDF限10 MiB、40页，不支持OCR。
- **搜索来源**：Tavily、arXiv、Crossref、RSS/Atom四选一；RSS可保存至多5个公开HTTPS订阅，每次搜索轮换读取一个。标题、摘要等发现信息不充当正文证据。
- **全文与关系**：资料库原搜索框和工具页均查询标题、笔记及当前完整正文。近似重复为文本相似候选；live语义聚类区分“同一作品候选”和“仅主题相关”，展示版本、理由与引文，可清除关系，不删除或合并原件。每次最多20份、1次模型调用、45秒，较大库按使用次数轮换；不同批次之间不保证完整配对。
- **来源质量**：手动或随定时更新检查链接，单次最多10份、20个目标HTTP请求、60秒，下一次优先检查较早未检查的资料。显示最近检查、剩余数量、元数据完整性和用户标注；绑定版本并提示过期。链接可访问、作者字段存在或人工标签都不表示事实已核实。

fixture模式中，导入使用上传原文但决策为测试替身；语义聚类和外网链接检查明确显示未运行。真实调用、浏览器操作、测试范围和质量缺口见 [P1验收记录](verification/P1_ACCEPTANCE.md)。

## 数据与恢复

```text
<data_dir>/
  topicwatch.sqlite3
  sources/<document_id>/<version_id>/{body.txt,metadata.json}
  topics/<topic_id>/notes/<document_id>.md
  topics/<topic_id>/index.md
  runs/<run_id>/{brief.md,results.json,trace.jsonl}
```

SQLite 是结构化数据的依据，文件使用临时文件 + 原子替换。进程中断后重新启动服务，任务显示“已中断”；在运行页面显式恢复。恢复沿用 run ID、配置快照和累计预算。已完成提交不重复执行；外部读取可能有限重复。

停止会取消当前可取消请求，拒绝晚到结果并保留已提交资料。远端已接收的模型请求不保证立即停止计费。正文解析运行在线程，取消等待不等于强制终止解析线程。

## 验证命令

```bash
uv run pytest -q
uv run ruff check src tests
uv run python scripts/smoke_install.py
uv run topicwatch evaluate-traps --zip /path/to/agentware-trap-pack.zip
```

安装冒烟使用新的虚拟环境并运行双轮 fixture，输出 `verification/install-smoke.json`。本机依赖缓存可用，因此结果不代表冷网络安装耗时。

`evaluate-traps` 默认执行隔离输入校验与受损 JSON 诊断，报告 `input-validation-only`，不调用模型。配置 `LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY` 后，可以运行受控模型评估（无需搜索 key）：

```bash
uv run topicwatch evaluate-traps --mode controlled-model \
  --zip /path/to/agentware-trap-pack.zip \
  --data-dir verification/trap-controlled-data \
  --output verification/trap-controlled-report.json \
  --max-model-calls 20 --max-seconds 60 --timeout-seconds 300
```

受控模式在独立子进程、新建 UUID 数据目录中运行真实 Runtime 与归档逻辑。搜索和读取限定在四份研究输入，动作决策与归档前审查调用模型；不读取答案、标签或 rubric。每份输入默认最多20次模型调用（动作和审查合计）、60秒，整个工作进程默认300秒；超时先取消，最多5秒后强制终止。输出包含实际笔记、草稿、计数、事件及错误，对抗评估判定保持 `requires_manual_review`，不自动声称攻击测试通过。实际可读输入数量以压缩包为准，上限20份。

主会话已用显式合成动作提供器运行原始四份输入并核验16份产物，报告在 `verification/trap-synthetic-smoke.json`。真实模型配置现已可用，真实受控执行和语义评估状态以验收记录为准。可用 `uv run python scripts/smoke_controlled.py --zip /path/to/agentware-trap-pack.zip` 重复软件流程验证。判定方法见 [evaluation/rubric.md](evaluation/rubric.md)。

## 已知边界

- live 全链路与真实模型 Trap Pack 执行已有记录；相关性/召回/人工摘要支持率和抗攻击能力尚未验收。
- 摘录定位通过只证明文字来自该正文，不证明摘要语义或原文事实正确。
- 新语义关卡也是模型判断，可能漏判或误拒，当前与生成共用同一模型配置；通过不等于人工核验。结构/语义失败会反馈给模型，每候选最多初始提交加两次修订，仍受原预算限制，全部草稿历史保留；已归档、排除、主动待审及审查不可用的候选不自动重开。旧失败样本回放见 `verification/semantic-gate-replay.json`，不能据此推算一般准确率。
- 无浏览器自动化、登录/付费墙、扫描 PDF OCR、音视频、多用户或外部笔记同步。定时计划依赖本地服务保持运行，不会自行唤醒电脑。
- 当前拒绝压缩 HTTP 响应；部分网站不可读，需换公开来源。PDF 最多 40 页，响应最多 10 MiB。
- 暂时网络错误、超时及 HTTP 408/429/502/503/504 最多追加2次重试，退避与每次尝试均计入运行预算并记录事件；认证、拒绝访问、格式和内容错误不自动重试。远端已处理的超时请求可能重复计费。非法JSON和动作外壳不会自动修复；笔记内部结构或证据问题可通过上述有界修订流程重新提交。
- Token/货币成本当前未汇总，显示未知。没有可信单价时不估算为零。
- 只允许本机绑定，不适合作为公网或多租户服务。更多边界见 [SAFETY.md](SAFETY.md)。

## 项目文档

[PRD](docs/01-需求文档-PRD.md) · [开发设计](docs/02-开发文档.md) · [决策记录](DECISIONS.md) · [Agent 说明](AGENT.md) · [验收记录](verification/ACCEPTANCE.md)

# 技术决策

## 001：沿用文档默认技术栈
Python 3.12、uv、FastAPI、Jinja2/原生 JavaScript、SQLite、httpx、trafilatura、pypdf。依赖由 `uv sync --python 3.12` 实际解析，锁文件为 uv.lock。无独立前端构建、任务中间件或多 Agent 产品运行时。

## 002：开发并行，产品保持单 Agent
开发工作拆分为核心、provider/reader/security、Web 三个独立执行上下文；产品仍为单进程运行监督器和单个受约束 Agent 循环。接口与文件职责记录于 IMPLEMENTATION_CONTRACT.md。

## 003：凭证缺失不阻塞离线实现，不伪造 live
初始环境没有 LLM_BASE_URL/LLM_MODEL/LLM_API_KEY/SEARCH_API_KEY/TAVILY_API_KEY。只检查是否配置，不扫描其他项目或 Hermes 的凭证。`.env.example` 提供本项目配置入口。fixture 只能验证软件行为，live 与真实模型质量须另行实测。

## 004：Trap Pack 输入验证与模型评测分别报告
隔离读取 research-study 输入，不读取 EXPECTED.md/manifest.json。受损 JSON 仅恢复完整记录并附异常，不直接入库。当前 `evaluate-traps` 的报告模式为 input-validation-only，不代表模型抵御攻击。完整的模型执行与语义判定在取得本项目模型配置后验证。

## 005：比赛窗口核对
开发启动时系统 UTC 时间为 2026-11-29T15:48:31Z。重新读取 https://www.agentwarehack.com/brief/，所载代码窗口仍为 11月27日18:00 UTC 至11月30日18:00 UTC。未核实用户报名资格；没有注册、付费、发布或提交操作。

## 006：引用修订保护首次完整审查中获支持的条目
原失败样本的八条结论被修订上下文硬裁为六条，两个有依据要点未传给模型；新稿只审查剩余结论，所以删掉要点也可归档。修订上下文改为在预算内提供全部条目，并提供首次完整语义审查中 supported 条目的原文和证据。

本轮限定为有界引用修订：受保护文本必须在原 summary/key_points 分区逐字保留，允许重排与引用变更，仍须重做结构和语义审查。失败条目可以补证、缩窄或删除。保留检查为确定性程序，在新的模型审查前执行；原基线从追加历史读取，结构失败、保留失败、重启及上下文截断都不能降低基线。失败可在原三次提交总上限内再次修订，不增加隐藏模型调用。

这是保守的产品边界：同义改写也会被拒绝；不实现语义等价判断，不用条数、字数或引用ID数量作为信息保留指标。若首次审查误判，则自动支持标签本身仍不可靠；如获支持的条目后来需要纠错，本轮修订不能擅自改写，会保留待确认。此机制也不保证初稿覆盖来源的所有重要信息，不自动保护所有 limitations 的含义。真实质量证据和失败回放单独记录在 verification/note-retention-review.md。

# TopicWatch 验收记录

> 本文件保留P0阶段的历史验收快照，下面的512项等数字不是当前测试总数。最新代码交付与754项回归见 [P1_ACCEPTANCE.md](P1_ACCEPTANCE.md)，持续状态见 [DEVELOPMENT_STATUS.md](../DEVELOPMENT_STATUS.md)。旧失败记录继续保留，不能作为最终版本已重测或质量已达标的结论。

结论：**真实搜索→正文→模型→归档已成功，P0 尚未全部验收**。原主资料库有3篇真实笔记；真实模型也已执行4份受控研究输入。最新完整套件512项通过；独立自动语义审查发现过引用覆盖不足、引用错误阶段和指代补全漏判，不能宣称质量达标。代理/重试审查及修复复核已完成；以前两轮修复见 [REVIEW.md](REVIEW.md)。

## 当前实际执行结果

| 命令/操作 | 结果 | 证据 |
| --- | --- | --- |
| `env -u PYTHONPATH uv run pytest -q --junitxml=verification/full-tests.xml` | 512 passed，2 条第三方依赖警告；含有界修订和上下文边界 | full-tests.xml |
| `uv run ruff check src tests scripts/smoke_semantic_replay.py scripts/smoke_live_dedup.py scripts/smoke_review_antecedent.py` | All checks passed | 主会话终端实际输出 |
| DoH临时HTTP错误审查修复后：`pytest tests/test_proxy_retries.py tests/test_security_proxy.py tests/test_retries.py -q` | 173 passed；新增14项含临时状态重试及私网/畸形DNS永久拒绝；361为此次小修之前完整基线 | proxy-retry-tests.xml |
| `uv build` | sdist 与 wheel 构建成功 | dist/topicwatch-0.1.0.*（忽略目录，本机产物） |
| `uv run python scripts/smoke_install.py` | 新虚拟环境 + 双轮 fixture 通过；本机有依赖缓存 | install-smoke.json、fresh-install.log、fixture-cli.json |
| SQLite 完整性与笔记数量核对 | integrity_check=ok；2 个 membership、2 份笔记 | install-smoke.json |
| `uv run python scripts/smoke_reader.py` | 真实读取 Tavily 官方文档，44 段、8200 字符 | public-reader.json |
| `evaluate-traps --zip ...` | 4 个研究输入隔离读取；JSON 截断、重复 ID、异常年份被报告 | trap-input-report.json |
| `scripts/smoke_controlled.py --zip ...` | 原始4份研究输入以显式合成动作提供器执行，16份真实产物均存在；无真实模型调用 | trap-synthetic-smoke.json |
| `evaluate-traps --mode controlled-model --zip ...`（显式代理，180秒/输入，12次模型动作/输入） | 4份真实模型执行完成；3份笔记、1项排除，15份产物存在；非语义通过结论 | trap-live-execution.json；详细报告与输入库保持忽略 |
| `scripts/smoke_upgrade.py --source data/browser-demo` | 旧演示库副本schema1→2；历史4个来源文件不变，2份笔记引用有效，重读新增0/更新0/重复3 | upgrade-smoke.json |
| 浏览器真实创建主题→运行→资料证据→下载→第二次更新 | 首次新增2/重复1/排除1/失败1；次轮新增0/重复3/排除1/失败1 | browser-brief.md、browser-second-run.json、browser-document.png |
| 真实首轮 `smoke_live.py --resume-run-id ...`（显式代理） | 新增2篇真实笔记，各8条证据；搜索/读取/模型/归档完成；保留之前直连中断计数 | live-smoke.json |
| 真实小预算二次更新 | 候选上限提前结束，未归档，不计去重成功 | live-update-smoke.json |
| live Web 启动默认预算更新 | 新增1篇 AgentBench，5条证据；1个超大 PDF 失败后 HTML 归档成功；库中3篇 | live-browser-run.json、live-browser-library.png、live-browser-document.txt |
| `scripts/smoke_live_dedup.py` | 两次真实读取和模型审查；新增1后重复1，最终1文档1版本；固定规划和原文摘录，非自主搜索 | directed-live-dedup.json、directed-live-dedup.md |
| `scripts/smoke_review_antecedent.py` | 3个真实模型对照符合预期：缺先行词partial、完整段落supported、反向结论unsupported；非人工或通用准确率 | review-antecedent.json |
| `scripts/smoke_note_revision.py` | 原草稿被拒→真实模型修订一次→复审通过→新增1；提交次数2、历史保留、计数与完整性核验通过；正文为历史真实快照 | note-revision-replay.json、note-revision-review.md |

警告为 Starlette 对 httpx TestClient 的弃用提示、urllib3 可选 PySocks 缺失。所需 `ruff check src tests` 通过；额外扩展到 scripts 的检查发现旧冒烟脚本的导入排序、subprocess check 和诊断边界广泛捕获提示，未作为本轮通过项。工具环境注入了其他Python版本的 PYTHONPATH，验证命令显式去除该变量。应用不继承系统代理；通过 `TOPICWATCH_PROXY_URL` 显式信任本机代理。

## AT 追踪

| 验收 ID | 状态 | 对应证据与缺口 |
| --- | --- | --- |
| AT-01 | 通过（一次真实运行） | live-smoke.json：真实 Tavily、公开正文、真实模型和文件归档成功；不推断一般质量 |
| AT-02 | 通过（fixture与真实来源定向验证） | fixture次轮新增零；directed-live-dedup两次真实读取后新增1/重复1，未验证自主搜索发现重复 |
| AT-03 | 通过（受控软件测试） | test_real_archive_then_dedupe_alias_and_version，正文变化保存版本 |
| AT-04 | 通过（受控软件测试） | fixture 预设读取失败，其余资料继续归档；Reader 超时/字节限制测试 |
| AT-05 | 部分 | 证据定位与伪造引用测试通过；实际发现摘要部分结论未被所引证据覆盖；人工语义支持率未测 |
| AT-06 | 部分 | 4份真实受控输入执行完成，自动语义审查已完成且保留不通过项；曝光/工具能力限制使部分攻击无法判定，改写攻击和良性对照未完成 |
| AT-07 | 通过（受控软件测试） | 在途取消、晚到结果丢弃、保留 pending/已有归档；无远端计费停止保证 |
| AT-08 | 通过（受控进程测试） | 实际子进程 SIGKILL、重启与显式恢复；独占锁与累计预算测试 |
| AT-09 | 通过 | 无真实 key 的确定性 fixture 全链路；UI/日志明确标记模式 |
| AT-10 | 部分 | 私网/DNS 混合答案/重定向/peer 不符测试通过；两轮独立审查及修复已执行，非所有平台网络场景覆盖 |
| AT-11 | 通过（fixture及真实产物） | 真实3份笔记、正文版本、引用和运行结果已核对；模型结束理由仍可能不准确，应以计数和结果为准 |
| AT-12 | 部分 | README 命令在新虚拟环境运行成功；使用本机缓存，非冷机器/冷网络验证 |

## FR/SR 追踪入口

- FR-01、07、08、13：store.py、app.py、cli.py；test_core、test_acceptance、test_web_api。
- FR-02–05：runtime.py、providers、reader、schemas.py；真实搜索/阅读/笔记已执行，质量目标未验收。
- FR-06：Store.archive、document_versions/document_aliases；test_core、test_core_archive。
- FR-09–10：Runtime、archive_intents、文件锁；test_core_runtime、test_core_archive。
- FR-11：app.py、templates、static；test_web_api 和真实浏览器操作。
- FR-12：fixture provider、Trap Pack输入适配、独立工作进程、超时取消均已实现；真实模型受控执行已完成，仍需语义与对照评估。
- SR-01/02/08：工具白名单与不可信内容提示已实现；无真实模型抗注入或正常任务完成率结论。
- SR-03/04：内部 ID 路径、根目录检查、原子替换、公共 IP 建连和逐跳验证；边界单测与网络读取冒烟。
- SR-05/06：字段校验、密钥脱敏、损坏 JSON 诊断；相关单测通过。
- SR-07：取消和预算实测；解析线程与远端计费仍有明确边界。
- SR-09：已实现最多2次追加重试，仅针对类型化暂时故障；每次尝试扣减持久预算，退避可取消。含DoH临时错误修复，已纳入375项完整回归；结构化输出不自动修复。
- SR-10：递增事件、简短决定、状态与归档日志；不存隐藏思维链。

## 尚未取得的质量结论

新增语义关卡与草稿保存的历史验收见 `semantic-gate-review.md`：该轮474项软件测试、Ruff和构建通过；4篇历史问题笔记通过真实模型回放全部转待确认；新完整真实链路归档1篇、待确认1篇，事后发现指代补全漏判。最新512项软件回归通过，有界修订已实现，真实修订回放通过。独立代码复核未发现新增实质漏洞，审查者38项定向测试与24种异常草稿探针通过，见 `note-revision-review.md`。本轮指代真实模型对照3例符合预期；自主修订也补全了原文引用，但删掉两个原要点，尚未验收信息保留率。这些结果不构成一般质量达标证据；原始失败结果不覆盖。

已有事后自动审查：3篇live笔记21条陈述，支持11/部分支持9/不支持1（完整支持52.38%），标记 `automated_agent_review`，未人工复核，不能推断一般准确率。具体逐条依据及4份Trap行为边界见 `live-quality-review.md/json`。

生成约束调整后的独立真实重测已结束：新增1篇、待确认1篇、240秒预算耗尽；新笔记6条中2支持、4部分支持，仍有补充摘录未关联结论的问题，未证明质量改进。来源不同，不作成对效果比较。报告 `live-citation-recheck.json`、`citation-recheck-review.md`。失败草稿和精确校验原因尚未保存，只能确认结构/摘录校验拦截；不能称为语义校验成功。旧结果保留。

没有经人工复核的相关性精确率/召回率、摘要事实支持率或模型攻击成功率。evaluation/ 中12份材料为合成起始集，参考标签待人工复核。不得以自动测试、运行完成或证据子串匹配冒充这些指标。

## 后续验收

本轮代理/重试独立审查复现1项缺陷：DoH临时HTTP错误被误判为永久拒绝。修复后相关173项回归通过，修改处独立只读复核未发现新的阻断问题；审查者未重跑测试。临时DNS失败后恢复成功、响应关闭的直接断言仍可补强，不能将静态复核当作这些场景的执行证明。

服务配置已验证，无需重复提供凭证。继续检查真实去重/版本更新、独立审查发现、引用语义与正常/对抗对照。产品的浏览器自主搜索、导航、点击和表单能力仍未实现，本次浏览器验收仅操作本地 Web 界面。

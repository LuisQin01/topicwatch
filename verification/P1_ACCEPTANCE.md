# TopicWatch P1 验收

本记录对照 `docs/01-需求文档-PRD.md` 的五项P1范围。五项软件功能已交付，两轮独立复核发现的四项不同实质缺陷均已修复，由主会话完成修复核验、全套回归、浏览器操作和服务重启回读，P1软件交付关闭。模型输出的通用准确率、人工引用支持率和长期无人值守可靠性不由测试结果保证。P0既有质量缺口仍见 `DEVELOPMENT_STATUS.md`。

## 功能与证据

| 范围 | 已交付行为 | 验证范围 |
| --- | --- | --- |
| 定时更新、到期提醒 | 主题级持久配置、启用/暂停、UTC存储与本地时间输入、持久幂等触发、错过周期合并、活动主题跳过、应用内提醒确认 | `tests/test_p1_automation.py` 覆盖重开库、入队后崩溃重放、并发、取消、回调预算及错误隔离；浏览器到期计划产生运行并暂停，提醒确认后重启仍保留 |
| 三类正式导入 | 阅读清单、Markdown、文本PDF上传，原始字节与解析预览同事务持久保存、隔离下载、提交、模型筛选及引用审查、幂等提交、历史保留 | `tests/test_p1_imports.py`、`tests/test_p1_originals.py` 与Web集成；浏览器三类均归档；两页PDF页码保留，新PDF浏览器下载与上传逐字节一致。Markdown和阅读清单另完成真实模型运行，各新增1篇 |
| 相似资料与跨URL关系 | 当前正文近似重复候选；模型区分同一作品候选与主题相关，逐成员引文、版本绑定、过期标记、清除关系，保留原件 | `tests/test_p1_library_tools.py`；真实模型7份合成资料对照，21对关系全部符合预设，未合并资料；不是一般准确率 |
| 全文与搜索来源 | 原资料库页面和工具页查询标题、笔记、当前完整正文；主题配置Tavily/arXiv/Crossref/RSS-Atom，新运行保存来源快照 | 正文尾部标记、跨主题隔离和路径边界测试；浏览器全文命中；arXiv、Crossref、RSS真实接口各返回2条 |
| 周期链接与来源质量 | 随计划或手动检查，轮换选择；检查历史、请求预算、剩余数量；元数据标签和用户判断分开、版本过期提示 | `tests/test_p1_quality.py`；受限/失效/跳转等HTTP桩；公开页面真实探测200，上传材料标为本地而不发网络请求 |

## 执行记录

- 修复后全套：`env -u PYTHONPATH uv run pytest -q --basetemp /Users/luis/.hermes/cache/scratch/p1-integrated-final --junitxml=verification/p1-post-review-tests.xml`：**754 passed，2 warnings，61.68秒**，包含实际执行生产JS的Node竞态回归。警告来自Starlette TestClient的httpx弃用提示与可选PySocks依赖。此前731项结果保留在 `p1-final-tests.xml`，只是修复前基线。
- `env -u PYTHONPATH uv run ruff check src tests scripts/smoke_p1_identity.py scripts/smoke_p1_import_live.py scripts/smoke_p1_sources.py scripts/check_p1_web.py`：通过。
- `env -u PYTHONPATH uv build`：sdist和wheel构建成功。此轮没有重做冷网络安装。
- 广域 `ruff check src tests scripts` 曾失败：新P1脚本的问题已修正；旧 `probe_services.py`、`smoke_install.py`、`smoke_reader.py`、`smoke_upgrade.py` 的7项既有lint问题未在本次改动范围内处理，不能声称所有历史脚本lint全绿。
- 独立复核批次 `deleg_98a854f4`、`deleg_978cb112` 的四项问题均由主会话核验关闭；复核报告本身针对修复前代码，没有将其表述为修复后的无缺陷背书。

| 复核发现 | 修复与核验 |
| --- | --- |
| 上传只保存解析结果，丢失原始字节 | SQLite原件BLOB与预览同事务写入；按主题检查后下载并校验SHA-256。三类文件字节保真、重启、跨主题隔离、事务失败回滚和旧数据缺原件回归；浏览器真实下载PDF字节一致 |
| 非Tavily操作错误依赖搜索密钥 | 通用初始化仅要求模型配置；Tavily运行在付费请求前校验搜索密钥，直接search也校验。`test_operation_credentials.py` 覆盖三种公共源、Markdown归档审查、语义聚类、provider复用切源及缺失模型配置，均使用合成HTTP响应，不是新的远程模型调用 |
| 质量表单乱序响应与切换期间保存会串写 | 加载代次、资料身份、保存快照绑定；加载/失败期间禁编辑和提交，丢弃旧请求结果。`tests/js/p1_quality.test.cjs` 执行实际p1.js并控制响应顺序；浏览器保存两份独立标注并切换回读，HTTP确认各自内容 |
| 单个底层连接异常阻断整批检查 | 捕获SafeTransport实际抛出的httpcore网络、超时和协议异常，单条记unknown并更新检查时间，继续下一条。真实传输层配离线后端的5类异常先失败后通过，链接/调度64项通过，见 `p1-links-fix-tests.xml` |

## 真实调用的边界

### 正式导入

[p1-import-live-20261130T104401Z-a7d0e69b.json](p1-import-live-20261130T104401Z-a7d0e69b.json) 记录正式 `prepare → submit → Runtime.wait`，未替换模型动作或引用审查。

- Markdown来自既有公开来源的有限原文摘录，真实动作与审查后新增1篇，无额外搜索。模型HTTP尝试4次、成功3次；失败尝试保留并计预算。
- 阅读清单包含同源公开URL，真实读取、动作与审查后新增1篇，无额外搜索；后续链接探测HTTP 200。
- 两例均核验预览、持久提交关联、归档正文、导出与质量读取。自动引用审查通过，不代表人工事实支持率。
- PDF解析、页码和归档通过生产Runtime测试及浏览器fixture；本轮没有单独执行“上传PDF→真实模型”的全链路。

### 搜索适配器

[p1-source-probe-20261130T104844Z.json](p1-source-probe-20261130T104844Z.json)：查询 `robot learning`，arXiv/Crossref/RSS各返回2条，单次探针无自动重试。仅证明公开发现接口成功，不证明完整正文可读、相关性或召回率。

### 语义关系

[p1-identity-20261130T105225Z-7fad428b.json](p1-identity-20261130T105225Z-7fad428b.json)：固定合成资料、真实推理；预期标签在请求前写入且未提供给模型。一次真实HTTP请求：同一作品的原版/转述归入 `same_work`，不同检索论文只归 `related_topic`，同标题不同领域与无关材料不分组。21对关系全部匹配，原数据库文档与来源文件不变。

这是一组易解释的小样本，无人工盲标评估；实际结果内部 `inference_provenance=injected_provider` 表示注入了计量用的LiveProvider子类，外层计量记录确认真实HTTP成功。历史探针的文件哈希集合覆盖sources，未覆盖topics下的Markdown笔记；脚本已修正后续采集范围。不要将此项扩大为所有文件均经历史哈希核验。

## 浏览器与主服务

浏览器实际操作使用隔离的fixture库 `data/p1-web-smoke`，不是生产模型质量测试。已完成Markdown、两页PDF、去重阅读清单的预览与提交；全文搜索仅正文出现的“海鸥灯塔验收”；到期计划触发后暂停；提醒确认；来源配置保存；查看近似资料、聚类模式提示与质量入口。

随后通过实际HTTP重新读取，`scripts/check_p1_web.py` 的10个检查全部通过，证据为 [p1-web-readback.json](p1-web-readback.json)。DOM与截图：[p1-final-browser-dom.txt](p1-final-browser-dom.txt)、[p1-final-browser.png](p1-final-browser.png)、[p1-library-browser-dom.txt](p1-library-browser-dom.txt)。

四项修复集成后重启两项服务，重新运行原有10项HTTP检查全部通过：[p1-post-review-web-readback.json](p1-post-review-web-readback.json)。浏览器新上传PDF并点击“下载原件”；保存资料A/B不同标注后切回A，选择、标签、依据与结果一致，可见控件未遮挡。新DOM与截图：[p1-post-review-browser-dom.txt](p1-post-review-browser-dom.txt)、[p1-post-review-browser.png](p1-post-review-browser.png)。下载原件字节/SHA-256、A/B持久标注、主服务和旧产物另有10项检查全部通过：[p1-post-review-readback.json](p1-post-review-readback.json)。浏览器正常切换验证与受控JS乱序回归分开计证。

主服务使用原库 `data/live`，地址 http://127.0.0.1:8765 。四项修复已重启加载，health为live，工具页200，原3篇资料仍在；原主题计划默认关闭，未擅自开启周期模型调用。最终回读见 [p1-post-review-readback.json](p1-post-review-readback.json)。工具入口：

http://127.0.0.1:8765/topics/9bf1ee35-0286-4149-bfd8-98aa93e13808/workspace

已再次核对原清单的24份旧产物（含笔记、失败输出及数据库文件），全部哈希未变：[p1-post-review-readback.json](p1-post-review-readback.json)。此前结果保留在 [p1-original-preservation.json](p1-original-preservation.json)。没有提交、推送或对外发布。

## 使用限制

- 调度依赖服务进程和电脑保持运行；没有操作系统唤醒或开机自启。轮询及串行回调会产生延迟，不是准点实时调度。提醒没有邮件、日历或桌面通知。
- 语义聚类每次最多20份、48,000字符上下文、1次模型调用、45秒，按暴露次数轮换；跨批次不保证完整配对。输出只是可撤销候选关系，未完成真实网页大样本精度/召回率验收。
- 全文检索扫描当前正文和笔记，非向量检索；当前未做大库性能验收，不检索所有历史版本。
- 链接检查单次最多10份、20个目标HTTP请求、60秒。代理DoH请求另受既有网络层约束。可访问不代表内容正确；401/403只记受限，不推断来源不可靠。
- 上传PDF最多10 MiB/40页且须有文本层；不做OCR。解析线程取消等待不等于强制终止线程。
- 原件留存从此次修复后的新上传开始；旧版本仅保存解析结果的导入无法恢复原始字节，界面明确提示，不伪造原件。
- 搜索结果元数据、来源自述、用户质量标签、自动引用审查、人工事实核验是不同证据层级。既有P0相关性/人工支持率/抗注入缺口仍然存在。

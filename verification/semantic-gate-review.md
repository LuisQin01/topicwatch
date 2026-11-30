# 归档前语义审查与草稿保存验收

## 已实现

live运行在include归档前保存草稿、校验结构与摘录，再发起独立的模型审查请求。请求只提供每条摘要/要点实际关联的摘录，不提供未引用摘录或全文；模型与生成共用配置。程序要求完整、唯一的条目列表全部supported且limitations_consistent为true，才归档。缺失或伪造通过标记不生效，审查不可用转待确认。审查尝试共用持久模型预算、有限重试与取消；预算耗尽或取消保留未批准草稿。

草稿与审查阶段追加保存至SQLite candidate payload，results.json完整导出；运行页可展开历史、具体字段诊断和原草稿。展示不授予批准或入库能力，页面需要刷新审查区。fixture只跑结构校验，记录not_run_fixture。

## 软件验证

最新完整测试：474 passed，`ruff check src tests scripts/smoke_semantic_replay.py`及sdist/wheel构建通过，记录在full-tests.xml。覆盖模型响应不完整/重复/未知条目、伪造passed、预算耗尽、暂时错误重试、吞掉取消后的晚到结果、字段诊断、持久化重开/导出、跨运行拒绝和页面XSS。仍有第三方TestClient弃用与可选PySocks警告。

独立只读审查发现P2：LiveProvider.action提前校验Note，导致结构错误草稿尚未到Runtime就被丢弃。已修为只在live适配器延后内部笔记校验；工具及动作外壳继续严格检查，候选归属在保存前检查。真实HTTP适配器+Runtime的隔离回归覆盖缺失evidence_ids、非法limitations、空笔记和None，转待确认并保存字段位置。旧provider拒绝空字典的断言已由运行器拒绝归档与保存诊断的断言替代。未知JSON字段名也递归脱敏。

修复后的独立只读复核已完成，限定范围未发现新增实质缺陷；审查者执行20项定向回归通过，覆盖草稿诊断、非法动作拒绝和截断提示，未重复全套或调用外部服务。主会话完整474项通过仍为全套执行证据。该结论不代表模型质量达标。

## 原失败样本真实模型回放

报告：semantic-gate-replay.json；独立库：data/semantic-gate-replay。4个历史笔记及正文快照只读加载，规划/正文读取固定回放，只有审查调用真实模型；未重新搜索，不是新的自主搜集，也不是人工评分。

4篇均转needs_review，0篇归档。27条陈述的模型判断为12支持、12部分、3不支持。识别了OpenAI原笔记的遗漏引用与limitations矛盾、SWE-bench过滤阶段错误、AgentBench分类引用遗漏、experiments目录与工件引用缺失。总数已程序核对。不把这些已知问题样本推算成一般准确率。

浏览器已实际打开待确认记录并展开最终审查，截图semantic-review-browser.png、DOM记录semantic-review-browser.txt；页面能查看审查原因与折叠草稿，未见明显遮挡。此验证不表示产品具备自主浏览器能力。

## 新真实搜集及仍存在的漏判

报告：semantic-gate-live.json；独立库：data/semantic-gate-live；run：4b1869f3-fdaa-4697-bd79-ab1805fde0d2。

真实搜索、读取、生成、审查和归档已运行。结果新增1、待确认1、未完成7，11次模型调用、2次读取、1次搜索；因连续无进展结束。没有完成目标的两篇收录。

SWE-bench Goes Live!被摘录定位校验拦截，保存完整草稿，诊断quote_not_found，位置evidence[1].quote。新归档是OpenAI《Why we no longer evaluate SWE-bench Verified》，文档449d9e69-11b6-480e-be98-6956832a876e；审查模型将8条陈述均判为supported。

主会话事后检查（automated_agent_review，human_reviewed=false）发现至少一处残留引用缺陷：key_points[3]声称“在尚无新的无污染评测之前报告SWE-bench Pro的结果”，但唯一引用e10/p010只是“Until we have those, OpenAI recommends reporting results for SWE-bench Pro.”。“those”的先行内容未在所引摘录中提供，审查模型仍把它展开为新的无污染评测并判supported。这说明实际审查存在漏判；保留新笔记和模型原始判定，不手工修复后冒称模型改进。

因此，本轮证明了关卡执行、旧问题拦截、正常归档路径和可追溯失败记录，未证明摘要支持率达到PRD目标。模型可能漏判或误拒；人工质量验收、真实重复/来源更新专项仍待完成。原data/live的3篇笔记未覆盖。

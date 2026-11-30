# 真实公开来源定向去重验收

## 结果

执行脚本：`scripts/smoke_live_dedup.py`。详细记录：`directed-live-dedup.json`。隔离库：`data/directed-live-dedup`。

固定公开网址：`https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/`。

两轮都通过生产Reader重新获取网页，并调用真实模型审查原文摘录。第一轮 `02161d34-1c55-48ad-a527-79d94f327f1e` 新增1；第二轮 `13c1c090-f221-4df6-8117-1611954c99ea` 重复1、新增0。两轮的document_id和version_id一致，最终1份文档、1个版本。真实读取2次、模型审查2次，两个审查结果均通过。事后只读SQL复核身份一致，SQLite integrity_check=ok。

## 验证范围

规划、候选选择与笔记构造由脚本固定。笔记引用网页中实际存在的原始段落，未伪造或修改来源内容；模型只执行语义审查。结果中的search_calls对应固定网址目录查询，不是Tavily网络搜索；model_calls包含固定规划动作与真实审查，真实请求次数另记live_review_attempts。

本项证明真实读取、审查和存储链路可识别未变更内容并避免新增文档/版本。不证明模型自主搜索后能选中重复材料，不证明来源发生变化后的真实版本更新，不评价研究摘要质量、召回率或通用准确性。旧资料库和旧失败报告保持不变。

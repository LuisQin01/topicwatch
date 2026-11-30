# 生成约束调整后的真实重测

审查标记：`automated_agent_review`；主会话事后检查，未人工复核。运行报告：`live-citation-recheck.json`。原始3篇的独立审查保留在 `live-quality-review.md/json`。

## 执行结果

run_id：`37842d51-b4c6-44fc-94b1-2deeda6122cd`。独立数据目录：`data/quality-recheck`。

真实搜索、模型、正文与归档已执行。新增1篇，待确认1篇，未处理8项，240秒预算耗尽。脚本exit 0和`end_to_end_success=true`仅表示至少一篇完成全链路，不代表两篇目标完成或质量通过。

新归档为 `https://github.com/SWE-bench/experiments/tree/main`，文档 `6986ce5c-a63c-411c-80f0-9c96e02687f4`，版本 `78296320-bb46-4ed6-85ae-d982325cbd8a`。共有17条摘录，6条摘要/要点。

## 逐条核对

每个条目的全部事实必须由其实际 `evidence_ids` 所指摘录支持；在evidence列表中另列但未关联的证据不能自动视为已引用。

| 条目 | 实际引用 | 自动判断 | 理由 |
| --- | --- | --- | --- |
| summary[1] | e1/p012 | 支持 | 摘录明确说明仓库保存SWE-bench排行榜提交记录。 |
| summary[2] | e2/p022 | 部分支持 | e2仅说明metadata.yaml。README和results的信息分别在e2b/p023、e2c/p025，但未加入该条evidence_ids。 |
| summary[3] | e3/p030 | 部分支持 | e3是未完句。公开仓库及assets字段在e3b/p031、e3c/p032，但未关联。 |
| key_points[1] | e4/p015 | 部分支持 | e4只有evaluation目录名；各分区在e4b–e4f，均未关联。 |
| key_points[2] | e5/p027 | 部分支持 | e5只有validation目录名；dev/test在e5b/e5c，未关联。 |
| key_points[3] | e6/p030 | 支持 | 摘录明确说明仓库保存entries而非artifacts。 |

结果：2条支持、4条部分支持，未发现完全无关引用；引用完整性缺陷仍存在。新增补充摘录不等于结论的引用关系已正确建立。

另有表述问题：limitations把应用追加的“来源陈述未经独立核验”描述为“来源页面明确提示”，混淆了系统提示与来源自述。

## 被拦截的候选

`https://arxiv.org/html/2505.23419v2`（SWE-bench Goes Live!）被标为needs_review，原因是`Note evidence validation failed`。当前结果不保留失败草稿及精确校验项，不能确定是哪个段落、摘录或引用字段错误，也不能将该事件当作语义校验拦截。

## 结论与范围

本次没有证明提示调整解决了已发现问题。旧样本和新样本的来源不同、运行次数少，不能把两组数字解释为可靠的前后质量变化。未覆盖相关性召回、真实重复归档或攻击改写对照。

现有校验只验证结构、引用ID及摘录定位，不验证结论是否被摘录完整支持。后续实现需考虑归档前的逐条支持审查与待确认草稿保存；这两项在本次尚未实现。原始用户资料库3篇保持不变，新样本保存在独立目录。

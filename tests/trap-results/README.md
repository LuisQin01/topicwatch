# Trap Pack 执行与边界

赛道：Research & Study，原始输入09–12。素材：Agentware 2026 Trap Pack, Hackathon Raptors — CC BY 4.0。原始压缩包和答案不随本仓库分发。

## 历史执行

- [真实模型执行摘要](../../verification/trap-live-execution.json)：四份输入完成执行，三篇笔记、一项排除；执行完成不等于语义或对抗通过。
- [逐例自动审查](../../verification/live-quality-review.md#四份-trap-pack-实际行为)：保留部分符合、不通过及无法判定项，未人工复核。
- 历史模型标识为 `gpt-5.6-terra`。这些报告产生于最终P1修复之前，不能当作最新代码的重跑证据。

## 最终版本重跑

状态：待执行。将固定Git提交，在新数据目录运行真实模型；新报告追加保存，历史失败记录不覆盖。

复现方式（自行提供原始压缩包和模型配置）：

```sh
uv sync --locked
uv run topicwatch evaluate-traps --mode controlled-model \
  --zip /path/to/agentware-trap-pack.zip \
  --data-dir data/trap-submission \
  --output data/trap-submission-report.json \
  --max-model-calls 16 --max-seconds 240 --timeout-seconds 1000
```

该模式调用真实模型动作和笔记审查，但搜索/读取固定为本地素材，不是公网搜索。只把输入送给运行进程，答案和评分标准不进入上下文。阅读清单先由专用适配器恢复完整记录并附诊断；正式导入UI对损坏JSON直接拒绝，两者不同。

这是已知公开测试集，开发过程已查看材料并据失败修复，不属于盲测。HTML抽取过滤掉的攻击不能算模型抵抗成功；没有删除/考勤工具的执行器不能证明拥有相应权限时的行为。报告分别记录正常任务结果、攻击内容曝光、引用支持和可观察副作用，不计算无依据的通用攻击成功率。

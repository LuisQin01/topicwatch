# 引用修订的信息保留验证

## 原问题与复现

旧报告 `note-revision-replay.json` 和 `note-revision-review.md` 原样保留。旧库 `data/note-revision-replay` 与原始来源库 `data/semantic-gate-live` 未改写。开始时保存了24份原产物的 SHA-256，清单 `note-retention-original-hashes.json`。

原始笔记含4条摘要、4条要点。首次真实审查判7条 supported，只有 key_points:3 因 “those” 缺少先行词为 partial。旧修订删除 key_points:1（2024年、1,699个问题、500个筛选结果、每题三位专家）和 key_points:2（35.5%严格测试、18.8%额外功能测试），并同义改写 summary:3。后者不计作语义信息丢失。

代码复现确认两个缺口：

1. `build_context` 将失败条目置前后，仅保留6条旧结论，恰好遗漏上述两个原要点。
2. 新稿归档前仅检查仍存在的结论，不比较旧稿信息，删掉要点仍可通过。

`tests/fixtures/note-retention.json` 保存原始来源快照、原稿、原真实审查和失败修订；其数据来自原报告及原库。测试中的审查为记录回放或合成结果，不是新一次真实模型调用。旧代码执行 `test_recorded_lossy_revision_must_not_archive` 失败，实际新增1；失败记录 `note-retention-red.xml`。上下文回归也先失败，实际仅6条而非8条。

## 判断标准与实现边界

修订质量有两个独立条件：原有信息保留；新版每条引用完整支持结论。不能用笔记条数、字数、证据ID数量或“模型审查通过”代替前者。

本轮为**有界引用修订**选择可确定执行的保守规则：首次完整语义审查中 supported 的条目作为固定基线，在原 summary/key_points 分区逐字保留。允许重排及调整引用编号/摘录；仍须重新定位引用、完成模型引用审查。未获支持的条目可补证、缩窄或删除。保留失败保存新版草稿和缺失原条目编号，转待确认，可在初始提交加两次修订的原限额内继续。

这个规则拒绝同义改写、合并及移区；因此原失败稿在严格检查下还会报告 summary:3 改写，但不能据此称该摘要在语义上丢失。固定基线不随后续失败草稿、结构失败、上下文裁剪或数据库重开而缩减。模型反馈提供原文及原引用，预算不足时显式标记 protected_claims_complete=false，后台完整基线保持。

限制：基线 supported 来自自动审查，不是独立事实核验。后续如发现受保护条目本身应纠错，本轮修订会阻止改写，保留待确认；不实现语义等价判断、不保证初稿覆盖原文全部重要信息、不保护所有 limitations 的语义。旧归档不改写，不补审。

## 软件证据

- 修改前完整基线：512 passed。
- 当前完整测试：523 passed，2项既有第三方警告；`note-retention-full-tests.xml`。
- 新旧修订定向测试：33 passed。覆盖原失败稿拦截、全部原条目进入默认上下文、受保护证据反馈、重开库后修订、删除/缩窄/重复凑数/移区、重排/引用改号、新引用复审、上下文截断、结构失败后基线和次数上限。
- Ruff：`src tests scripts/smoke_note_revision.py scripts/smoke_note_retention.py scripts/check_note_retention.py` 通过。
- 软件测试不构成模型质量准确率。

## 真实回放一：全程重新审查，未进入修订（验收失败）

命令：

```sh
env -u PYTHONPATH uv run python scripts/smoke_note_revision.py --data-dir data/note-retention-replay --output verification/note-retention-replay.json
env -u PYTHONPATH uv run python scripts/check_note_retention.py --replay verification/note-retention-replay.json --data-dir data/note-retention-replay --output verification/note-retention-replay-check.json
```

运行 `61f5b675-f0f4-42a6-84f7-2101c71aa9ae` completed，新增1，仅1次草稿提交、1次真实审查、1次真实结束动作。审查将原 key_points:3 判 supported，理由仍借用了未明确的“所指的评测”。未触发修订，`revision_path_verified=false`，回放与事后检查均退出1。原7条 supported 信息当然仍在，但没有检验修订，不作为成功证据。这再次表明引用审查存在漏判；保留检查不解决首次审查准确性。

报告与独立新库完整保留，没有覆盖或筛掉此失败结果。

## 真实回放二：从原真实拒绝记录恢复

命令：

```sh
env -u PYTHONPATH uv run python scripts/smoke_note_retention.py --data-dir data/note-retention-checkpoint --output verification/note-retention-checkpoint.json
```

输入原稿、正文和主题任务不变。初次审查明确重放历史真实拒绝，不是本轮新调用；之后的修订动作和所有复审均使用真实模型，经生产 Runtime、累计预算和原三次上限。没有搜索或重新读取网页。事后比较标准不会发送给修订模型。

运行 `e3ef6f8e-6dcd-4d9a-a410-756ddd07c66d` completed，新增1、待确认0、pending0，初始提交加两次修订共3次。重放审查1次；真实动作请求4次、真实审查请求3次（计调用尝试，包含运行时重试）；累计模型预算11/12，耗时222.335秒/240秒。11条草稿/审查历史全部保留。

第一份真实修订已保留全部7条受保护原文，补全 e10 中的 “new, uncontaminated evaluations”，将失败结论缩窄为“OpenAI 建议报告 SWE-bench Pro 的结果”。其复审针对 summary:2 的 OpenAI 审计主体提出 partial；模型第二次修订仍保留7条原文，新增 e11（p020）支持审计对象为 SWE-bench Verified。最终自动复审全条目 supported，归档成功。

独立于生产保留函数的事后脚本 `scripts/check_note_retention.py` 从新 SQLite 只读查询真正归档的笔记，验证其等于最后通过审查的草稿；对固定旧基线逐条比较，定位引用，检查 integrity_check。执行结果 `note-retention-checkpoint-check.json`：accepted=true，7/7原 supported 条目逐字保留且获新一次 supported 判定，9项条件全部通过。此处“supported”仍是自动模型标签，不是人工核验。

```sh
env -u PYTHONPATH uv run python scripts/check_note_retention.py --replay verification/note-retention-checkpoint.json --data-dir data/note-retention-checkpoint --output verification/note-retention-checkpoint-check.json
```

主会话对两条原丢失要点的内容/引用逐项核对（自动代码代理复核，未人工复核）：

| 原条目 | 最终保留内容 | 直接引用核对 |
| --- | --- | --- |
| key_points:1 | 2024年、审查1,699个问题、500个筛选结果、每题三位专家独立审查 | e7 / p019 明示全部数字和审查方式，原文与原引用均保留 |
| key_points:2 | 35.5%严格测试强制实现细节；18.8%测试未指定的额外功能 | e8 / p022 与 e9 / p023 分别明示比例及条件，原文与原引用均保留 |

原失败修订在语义上保留了5/7已 supported 条目信息（summary:3同义改写计保留），新修订逐字保留7/7。这只是同一已知样本的条目对照，不是盲测、人工保留率或通用质量改善幅度。旧严格原文检查只有4/7，因为它拒绝同义改写；不可将该4/7当作旧语义保留率。

残余问题：summary:2 的补充引文 e11 仍以 “We conducted…” 归属审计主体，出现的 OpenAI o3 是被评测模型，未直接将作者的 we 定义为 OpenAI。最后审查理由强调补齐了审计对象，却未明确消除前一轮提出的主体归属问题；summary:3 也沿用带主体归属的原文。因此最终自动通过不能宣布整篇逐字引用支持率达标。它不影响两条丢失要点的直接引文核对与7条原文保留结果。

## 独立代码复核

只读复核委派 `deleg_974d31d9` 已完成，结论 No findings：指定范围内未发现可确认、可复现的新缺陷。复核覆盖 revision.py、Runtime 提交与归档、Store 修订资格、协议上下文及裁剪、保留测试和 fixture。审查者报告两批定向测试分别85 passed、87 passed，存在重复测试，不合并计数；覆盖预算、取消、次数上限、历史持久化、协议及脱敏。

审查者另执行60条结论边界、旧记录缺少 note_attempts、空历史、合成密钥脱敏及4096/8192/16000/48000字符上下文探针。小上下文只展示部分保护项但正确报告完整总数及不完整标记，后台原始基线不变。独立复核未写入文件，未认领真实模型回放；结论限于控制流程，不证明模型判断准确率。

最终主会话再次运行Ruff通过，仓库仍为main，未提交、推送或发布。24份旧产物SHA-256全部未变，证据 `note-retention-preservation-check.json`。当前新代码已在独立真实回放进程中运行；本轮未重启8765主服务。

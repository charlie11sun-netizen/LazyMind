# LazyMind 受控工作流评测

本基准覆盖 LazyMind 的四个内置工作流，每个工作流 5 题。Regime A 的 9 题检验动态路由、分支选择和审批。Regime B 的 11 题检验中途变更、局部失效刷新、版本回滚和故障恢复。自动化入口使用本仓库 Go Core 的 `lazymind_full` 链路，输入和工具模拟使用离线材料。

| 题号 | 工作流 |
| --- | --- |
| P1–P5 | `ppt-workflow` |
| W1–W5 | `writer-workflow` |
| R1–R5 | `paper-writing` |
| B1–B5 | `bid_tech_proposal_writer` |

## 目录

- [`handoff_pack/dataset/`](handoff_pack/dataset/) 收录任务的 JSON 和 JSONL、240 条原子验收清单、51 份输入及变更文件和 20 张操作卡。数据集里的 `workflow_package_path` 均相对于仓库根目录。
- [`handoff_pack/`](handoff_pack/) 提供评测 CLI 和无损导出脚本。验收清单以随附 JSON 为准。
- [`evalcore/`](evalcore/) 将本仓库 [`backend/core`](../../backend/core/) 的工作流 Core 封装为本地 JSON-RPC 子进程。
- [`real_eval/`](real_eval/) 和 [`eval/`](eval/) 分别存放工作流执行与评分逻辑、Core 客户端与模型客户端。

## 安装与编译

需要 Python 3.10+ 和 Go 1.25+。在 LazyMind 仓库根目录安装依赖。

```bash
python -m pip install -r benchmarks/workflow_eval/requirements.txt
cd benchmarks/workflow_eval/evalcore
go build -o evalcore .
cd ../../..
```

Windows 在同一 `evalcore` 目录执行 `go build -o evalcore.exe .`。构建产物和默认 `benchmarks/workflow_eval/runs/` 输出目录均由 Git 忽略。

## 零费用验证

以下命令均从仓库根目录运行。预检核对所有导出的任务、验收清单和 fixtures，并通过 JSON-RPC 心跳及实际发布验证四个工作流。微基准测量发布、状态投影、非法跳转拒绝以及合成 DAG 的失效传播与回滚，输出 JSON 和 Markdown。

```bash
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --preflight
python -m benchmarks.workflow_eval.real_eval.bench_core_latency
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --tasks B2 --dry-run
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --preset all20 --resume --dry-run
```

使用 `--list-tasks` 查看任务清单。可用下列命令把整套数据重导出到仓库外或 Git 已忽略的目录。

```bash
python -m benchmarks.workflow_eval.handoff_pack.export_dataset --out-dir benchmarks/workflow_eval/runs/dataset-export
```

## 单题及全量自动化评测

在运行环境中设置 `OPENAI_API_KEY` 和 `OPENAI_MODEL`。兼容服务可设置 `OPENAI_BASE_URL`，模型和地址也可用 `--model`、`--base-url` 覆盖。模型需要支持 Chat Completions 工具调用并返回输入、输出 token 数。若端点要求 `max_tokens`，加 `--token-limit-field max_tokens`。

把以下命令中的 `<INPUT_RATE>` 和 `<OUTPUT_RATE>` 替换为提供方每百万输入和输出 token 的美元单价。对免费的本地模型可将两项都设为 `0`。

```text
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --tasks B2 --input-usd-per-million <INPUT_RATE> --output-usd-per-million <OUTPUT_RATE> --budget-usd 2 --out-dir benchmarks/workflow_eval/runs/b2
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --preset all20 --workers 4 --input-usd-per-million <INPUT_RATE> --output-usd-per-million <OUTPUT_RATE> --budget-usd 5 --resume --out-dir benchmarks/workflow_eval/runs/all20
```

每题保存一份运行轨迹和确定性评分、一份交付物 JSON，并更新该次运行的 `summary.md`。同一输出目录用 `--resume` 跳过已成功保存的无运行错误任务，出错的题从头重跑。续跑时沿用模型、端点和生成参数。模型地址和密钥不写入结果。

预算以请求前估算和提供方返回的用量计算，按完整输入单价核算缓存 token。并发请求会先在同一个账本登记估算费用，超预算的请求会被拦下。请求中断或提供方未返回用量时，账本保留估算费用供续跑使用。服务商账单另以其实际计费为准。

## 汇总指标与独立盲审

运行结束后，`summary.md` 会提供整组 `lazymind_full` 结果及逐题明细。可离线重建已有结果的汇总表。

```bash
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --report-only --out-dir benchmarks/workflow_eval/runs/all20
```

| 汇总列 | 计算口径 |
| --- | --- |
| ECR-str | 严格通过数 ÷ 有轨迹的跑次数。出错跑次也纳入统计。 |
| Tok-AUC / USD-AUC | 严格通过的每次运行贡献 `max(0, 1 − 开销 / B_max)`，总和除以有轨迹的跑次数。默认各自采用本次报告的最大通过开销。跨批次对比时用 `--token-auc-max` 和 `--usd-auc-max` 给每批传入相同的上界。 |
| Recov / Eff-RPR / Cond-RPR / Redund | 在 Regime B 中统计恢复成功率、平均有效保留率和平均冗余重跑步数。恢复失败时有效保留率为 0。Cond-RPR 在恢复成功的跑次上求平均。 |
| Ill.Ex / HViol | 实际执行的违规动作和人工审批门控违规的累计次数。 |
| Sem-Stale | 已盲审跑次中，将作废内容作为当前结论交付的比例。报告同时显示盲审覆盖数。 |
| Avg Tok / Tok/Pass | 每跑平均 token 数，以及全部跑次的总 token 数 ÷ 严格通过次数。 |
| Total USD / Wall(s) / CoreRPC(ms) / DQS | 评测模型累计费用、平均墙钟秒数、平均内核 RPC 毫秒数和确定性质量均分。 |

独立盲审沿用原有四维评分规则（各 1–5 分）和 `Sem-Pass`、`Sem-Stale` 判定，向评审模型发送匿名交付物和任务材料。评审模型使用与被评测模型独立的 `--judge-model` 或 `OPENAI_JUDGE_MODEL`。可通过 `OPENAI_JUDGE_BASE_URL` 和 `OPENAI_JUDGE_API_KEY` 指定独立兼容端点和密钥。未配置时沿用 OpenAI 兼容运行环境。`--dry-run` 检查盲审提示词并报告数量，费用为零。

```bash
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --blind-judge --dry-run --out-dir benchmarks/workflow_eval/runs/all20
```

正式盲审使用评审模型自己的输入及输出单价，结果和费用账本保存在本次运行的 `judgments/`，汇总表会随之更新。`--resume` 跳过模型配置、交付物和提示词均相同的已审题目。

```text
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --blind-judge --judge-model <JUDGE_MODEL> --input-usd-per-million <INPUT_RATE> --output-usd-per-million <OUTPUT_RATE> --budget-usd 2 --resume --out-dir benchmarks/workflow_eval/runs/all20
```

## 与其他 Agent 的交付物做 Pairwise 盲评

将对方的同题交付物放入一个目录，每题一个 `<任务 ID>.json`。也支持已有的 `<任务 ID>__<系统>.json` 交付物文件。`task_id` 与文件名的任务 ID 对应，`artifacts` 以数据集里的槽位 ID 为键，值使用交付物文本、列表或结构化 JSON。`workspace_extra_texts` 可填补充文件名及正文。图片沿用导出格式的 PNG 验证元数据。

```json
{
  "task_id": "B2",
  "artifacts": {"final_proposal_markdown": "这里放完整标书正文"},
  "workspace_extra_texts": {}
}
```

评审沿用原版 RACE 的完整性、分析深度、指令忠实度及可读性与组织四维，每维 1–5 分。交换 A/B 位置各审一次，再对每份产物的四维评分取平均。总分差绝对值不超过 1 记平。严格偏好结果在两次偏好方向直接冲突时记平。整体、Regime A 和 Regime B 都有汇总，JSON 另给各维分差和原版统计检验。

默认取两个目录中的同题交集。指定 `--tasks` 时，所选题目须两边都有产物。`--out-dir` 指向保存了 LazyMind 交付物的原运行目录，评审模型与价格参数沿用独立盲审。可以先验证匿名提示词，再正式评审。

```text
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --out-dir benchmarks/workflow_eval/runs/all20 --pairwise-against <OTHER_AGENT_DELIVERABLES> --dry-run
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --out-dir benchmarks/workflow_eval/runs/all20 --pairwise-against <OTHER_AGENT_DELIVERABLES> --judge-model <JUDGE_MODEL> --input-usd-per-million <INPUT_RATE> --output-usd-per-million <OUTPUT_RATE> --budget-usd 2 --resume
```

结果默认写入该次运行的 `pairwise/`，也可用 `--pairwise-out-dir` 为不同对照组指定目录。`--resume` 单独复用输入相同且已完成的 A/B 或 B/A 判定。

## 原版 Chk 逐项评分

`--checklist-judge` 读取同一运行目录中已保存的交付物，由评审模型按原版提示词匿名判定[验收清单](handoff_pack/dataset/checklist_240.json)。每题 12 条，包含 5 条内容忠实度、4 条一致性和 3 条结构格式。每项记录通过或失败和证据。空交付物按原版规则记 0/12。

默认评审全量 20 题共 240 项。单题或子集可通过 `--tasks` 选择。先用 `--dry-run` 验证提示词与项目数，再用与独立盲审相同的评审模型配置和定价参数正式运行。

```text
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --out-dir benchmarks/workflow_eval/runs/all20 --checklist-judge --dry-run
python -m benchmarks.workflow_eval.handoff_pack.run_lazymind_eval --out-dir benchmarks/workflow_eval/runs/all20 --checklist-judge --judge-model <JUDGE_MODEL> --input-usd-per-million <INPUT_RATE> --output-usd-per-million <OUTPUT_RATE> --budget-usd 2 --resume
```

逐项记录保存在 `checklist/judgments/`。`checklist_summary.json` 和 `checklist_report.md` 给出整体、Regime A、Regime B 的 Chk 平均通过率、三个维度的通过率和 12/12 满分率。满分率为全对题数除以已评分题数，报告同时显示覆盖数。总览 `summary.md` 也显示 Chk 和 12/12。

## 多系统联合统计

联合报告从各系统已保存的 `traces/*.json` 读取结果。每个文件沿用 `trace` 和 `metrics` 结构，其中 `trace` 提供 `task_id`、`system_id`、生成 `model` 和整数 `seed`，`metrics` 提供严格完成、恢复、Token、费用和质量等指标。用重复的 `--run` 指定多个目录。`SYSTEM=DIR` 给单系统目录指定显示名，已有多系统实验目录可直接写 `DIR`。

```text
python -m benchmarks.workflow_eval.real_eval.analyze_publication --run benchmarks/workflow_eval/runs/all20 --run other-agent=<OTHER_AGENT_RUN_DIR> --out-dir benchmarks/workflow_eval/runs/comparison
```

`comparison.md` 和 `comparison.json` 汇总各系统指标、使用同一开销上界的 Tok-AUC 与 USD-AUC，以及原版按锚点 Token 预算计算的 B-ECR。以 LazyMind 为默认锚点，通过同题、同生成模型、同种子构造配对。严格通过采用双侧精确 McNemar 检验，恢复、冗余、违规、DQS 和 AUC 的差异使用配对置换检验。报告显示配对数和未配对数，提供整体、Regime A/B 及各工作流切片。

同一评审模型下的 Chk 结果也可配对，计算逐项通过率的差异和置换检验。原实验的 Chk 可用 `--checklist-summary <FILE>` 导入，系统名须与对应运行标签一致。联合报告只读已保存结果，调用 LLM 次数为零。

## 在 LazyMind UI 或 MCP 中逐题执行

1. 打开 [20 道任务操作卡](handoff_pack/dataset/LAZYMIND_TASK_PROMPTS.md)，选定题目，在 LazyMind 工作区创建对应工作流。外部 Agent 可先通过 LazyMind 的 **设置 → 助手** 连接 MCP，再用已连接会话操作同一个工作流。
2. 上传操作卡列出的初始 fixtures，填写澄清参数，发送首轮指令。初始上传时保留 `perturbations/` 下的文件，等卡片的触发点再使用。
3. 遇到 Regime B，等指定步骤达到要求的完成次数，再将变更材料和槽位操作提交到同一会话。`_core_patch_slots.json` 是槽位值的来源。在 MCP 中可先用 `list_artifacts` 确认可用槽位，再用 `patch_artifact` 更新。删除或回滚由操作者通过 LazyMind 的交付物版本界面执行。人工审批节点等操作者确认后再推进。故障注入任务的触发条件见 `tasks_20.json` 的 `fault_injections` 字段，自动化运行器在离线工具中注入这些故障。
4. 记录会话、路径、审批、刷新与保留的步骤以及最终交付物。按 [`checklist_240.json`](handoff_pack/dataset/checklist_240.json) 的该题 12 条验收项逐条判定。

## 给 Codex 或外部 Agent 的启动提示词

```text
在当前 LazyMind 仓库中打开 benchmarks/workflow_eval/README.md。先编译本仓库的 evalcore，运行 --preflight、内核微基准和 B2 的 --dry-run。报告实际验证结果。等我给出模型、预算和运行授权后，再运行 B2 或全量任务。

如果我指定用 LazyMind UI 或 MCP 跑某题，打开对应操作卡，只上传初始文件并按卡片设置澄清参数。在该会话等待卡片指定的步骤和完成次数，按顺序提交变更、版本操作和人工审批，最后用该题验收清单报告结果。
```

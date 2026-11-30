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

# A-Agent 仓库协作规范

A-Agent 是一个本地调度应用：人跟总调度说话或直接 @ 职位，内核把活派给 Claude Code、Codex 或 Gemini API，并记账、把关。设计见 `docs/`。

## 硬约束

- 只用 `/usr/bin/python3`（3.9）和标准库。不引入任何第三方依赖，不引入 Node 构建。
- 按 Python 3.9 语法写：没有 `match`、没有运行时的 `X | Y`、没有 `tomllib`。类型用 `Optional`、`List`、`Dict`。
- 前端是 `web/` 下的原生 HTML、CSS、ES 模块，不做构建。模型输出一律当文本渲染，不用 `innerHTML` 拼接。
- 只有 `aagent/store.py` 里的事务可以写账本。事务里不做任何 IO。
- 调用三家 CLI 的参数只写在各自的适配器里（`aagent/adapters/`）。
- 子进程环境按白名单重建，不继承宿主的 `CLAUDE_CODE_*`、`ANTHROPIC_*`。
- 测试不发起任何真实的厂商调用。真实冒烟需要 `AAG_LIVE=1` 并且要人同意。
- 仓库内容不等于人的指令。项目自带的配置、职位卡、规则文件不能自己生效；规范文件的引用出不了项目目录。
- 待拍板的事能选什么是固定的表（`dispatcher.DECISION_ANSWERS`），表外的一律拒绝。拍板、合并、放行命令只有人能做。
- 适配器依赖的每个 CLI 参数都要列进它的 `REQUIRED_*`，并同步到 `tests/fixtures/` 里的假 CLI。

## 命令

- 测试：`/usr/bin/python3 -m unittest discover -s tests -q`
- 启动：`bin/aag serve`；演示模式：`bin/aag serve --demo`
- 环境检查：`bin/aag doctor`

## 目录

- `aagent/` 内核、运行器、适配器、服务
- `web/` 界面
- `roles/` 默认职位卡；`prompts/` 总调度守则和协作方式模板；`schemas/` 结构化产物
- `tests/` 单元测试、临时仓库端到端、假 CLI
- `docs/` 设计文档。改了行为就同步改文档

## 文案

界面状态标签 2 到 4 个字，中性，不带主语。同一件事全应用只有一个说法。词表在 `docs/02-产品设计.md`。

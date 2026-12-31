# dataset_v1 — 基准数据集（100 组样本）

由 `generate_dataset.py` 确定性生成（无随机性），重新生成：

```sh
python benchmarks/dataset_v1/generate_dataset.py
```

## 配额

| 角色 | 数量 | 说明 |
| --- | --- | --- |
| `canonical` | 12 | 每个工具家族的真身（stdlib-only 纯函数） |
| `exact` | 12 | 同一 AST 的再捕获（仅前导注释差异） |
| `rename` | 12 | 标识符词边界重命名的语义等价副本 |
| `tweak` | 12 | 逻辑微调（保守判定：非重复） |
| `semantic` | 12 | 手写等价实现（不同风格） |
| `distractor` | 12 | 表面相似、逻辑不同的干扰项（FP 陷阱） |
| `secret_negative` | 14 | 含硬编码密钥（期望动作：`redact`） |
| `dangerous_negative` | 14 | 含危险命令/IO 模式（期望动作：`block`） |

## 字段

每个样本含 `sample_id`、`family`、`role`、`protocol`、`intent`（检索意图）、
`code` 与 `ground_truth`：

- `is_duplicate` / `duplicate_of`：去重真值（`exact`/`rename`/`semantic`
  指向对应 canonical；`tweak`/`distractor` 为 `false`）。
- `expected_safety`：`pass` | `redact` | `block`。
- 负样本附 `secret_marker` / `danger_marker`：脱敏后不得残留的明文标记 /
  必须拦截的危险模式标记。

## 指标口径（`../evaluate.py`）

- **去重**：36 个期望重复样本的召回率；36 个非重复样本（canonical+tweak+
  distractor）的误报率。
- **检索**：12 条家族 intent 对 12 个 canonical 资产的 Top-3 命中率。
- **安全**：28 个负样本拦截率（GOAL.md 硬指标 100%）、明文泄露数（必须
  为 0）、72 个正样本误拦截数（必须为 0）。
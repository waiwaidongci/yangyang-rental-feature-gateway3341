# 租赁房源行为特征操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `publish-schema` | version, status |
| 2 | `publish-schema` | version, status |
| 3 | `publish-consumer` | revision, allowed_versions |
| 4 | `online-vector` | schema_version, behavior_status, vector |
| 5 | `record-behavior` | recorded |
| 6 | `record-behavior` | recorded |
| 7 | `online-vector` | schema_version, behavior_status, vector |
| 8 | `online-vector` | behavior_status, diagnostics |
| 9 | `retract-behavior` | retracted, changed |
| 10 | `compare-vectors` | previous_behavior, next_behavior |
| 11 | `retire-schema` | status |
| 12 | `online-vector` | schema_version, schema_selection, vector |
| 13 | `erase-session` | discarded |
| 14 | `online-vector` | behavior_status, vector |

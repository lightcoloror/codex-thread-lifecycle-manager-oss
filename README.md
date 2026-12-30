# codex-thread-lifecycle-manager

中断后重放同一批任务，怎样避免重复接管？这个离线工具读取一份 JSON 快照，区分仍在运行、已有接手人、只提议过恢复和已有完成证据的任务。输出是供人核对的交接清单，不调用宿主、不发消息、不启动任务。

## 两次重放

使用 Python 3.10 或更新版本，在仓库根目录运行。无需安装依赖。

~~~sh
python -B lifecycle_manager.py examples/interruption.json
python -B -m unittest discover -s tests -v
~~~

[合成样本](examples/interruption.json) 有七个任务。第一次只有 `alpha` 进入交接清单，检查点为 `scan-3`。`charlie` 只有提议，`delta` 的完成记录通过一致性检查。下面的命令在内存中重放前一份计划，输出 `1 0`，第二次不再生成交接建议。

~~~sh
python -B -c "import json, pathlib, lifecycle_manager as m; b=json.loads(pathlib.Path('examples/interruption.json').read_bytes()); p=m.plan(b); print(len(p['proposals']),len(m.plan(b,p)['proposals']))"
~~~

也可用 `--prior` 显式指定前一次输出的 JSON 文件。程序只读这两个输入，结果写到标准输出。

## 判定规则

- `crash_window` 包含窗口编号、起止时间。时间范围包含两端，缺少时区按 UTC。任务和最近一轮的编号与窗口编号一起确定去重键。编号限 1–64 个字母、数字、点、下划线或短横线，首字符为字母或数字。
- 同一轮的相同输入只处理一次，互相矛盾的快照会拒绝整批。确认有人接管或仍在执行时优先跳过。仅能访问、已经加载都无法证明正在执行。
- `already_proposed` 只阻止重复提议。只有回执及内嵌证据都标记完成、三项编号吻合、验证字段为真且内容摘要一致，才标记 `verified_recovered`。摘要按样例的 JSON 键排序和紧凑编码计算，只证明内容一致，无法验证出具者身份或业务结果。
- 其余任务只有在最近一轮为 `interrupted` 或 `failed`、开始时间落在窗口内且运行状态无冲突时才进入 `needs_recovery`。交接前仍要检查接手人、部分产物和检查点。

合法计划退出 0。无法读取、输入冲突或前次计划不匹配时退出 2。只用虚构编号及检查点，样例不含真实会话或路由。

## 许可

[MIT](LICENSE) 候选文本覆盖本目录的代码和合成样例，发布前需由权利人确认。

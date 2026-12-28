# 文件与结果

工具前端使用宿主注册的 CalabashFiles（change 事件返回 ID、名称、状态）、CalabashResults、CalabashJobStatus。文件默认列表可追加/移除/清空，执行中冻结。不要给用户展示内部路径。

后端 `sdk.inputs()` 返回文件字典列表，例如 `[{"id": "f1", "name": "明细.xlsx", "size": 4096, "status": "ready"}]`。前端通过 CalabashFiles 的 onChange 获取文件列表，向业务接口传选中文件的 id。不要把整个字典传给 input_path，也不要直接对字典列表做 set 或用字符串 ID 判断列表成员。

在异步接口中按 ID 处理一个文件的示例（read_table 为工具自定义的同步解析函数）：

```python
from fastapi import HTTPException

async def read_selected(sdk, file_id):
    ready_ids = {item["id"] for item in sdk.inputs() if item["status"] == "ready"}
    if file_id not in ready_ids:
        raise HTTPException(400, "请重新选择可用文件")
    try:
        path = sdk.input_path(file_id)
    except (KeyError, OSError, ValueError) as error:
        raise HTTPException(400, "文件已变化或不可用，请重新选择") from error
    return await sdk.io(read_table, path)
```

列表中的状态只反映查询时刻。读取前仍需通过 sdk.input_path 检查当前快照。不要读取任意机器路径或覆盖输入文件。

sdk.output_path(name) 创建工具所属临时输出位置；处理成功后 sdk.add_result(path) 将完成文件写入持久结果服务。CalabashResults 在没有文件时不占空间，结果可下载；重新打开工具仍可查询历史结果。

聊天附件与工具输入是不同授权范围，不自动把所有聊天文件交给任意工具。模型只读取用户在当前对话明确发送的附件。

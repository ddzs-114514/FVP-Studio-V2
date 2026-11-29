# 操作正在运行的桌面 Studio

用「启动桌面候选版.bat」打开工程。Windows 同一用户下的 Claude、Codex 或本地脚本都可以连接这个窗口。每次命令可来自不同进程。窗口通过 Qt 本机命名管道收发 UTF-8 JSON，编辑操作在窗口的主线程执行。启动桌面时传入 `--no-agent` 可关闭本次窗口的接口。

在本项目根目录运行：

```powershell
.\studio-agent.cmd --list
.\studio-agent.cmd --pid 12345 state
.\studio-agent.cmd --pid 12345 scene.read
.\studio-agent.cmd --pid 12345 --file request.json
```

从其他工作目录或新对话中也可以直接发现窗口：

```powershell
& '<Studio安装目录>\studio-agent.cmd' --list
```

用列表中的实际 PID 替换示例。只有一个窗口时可以省略 `--pid`。项目入口使用已按 README 安装的桌面 .venv 中的 Python；如移动了安装位置，将 `FVP_STUDIO_DESKTOP` 指向含 `main.py` 和 `.venv` 的桌面目录。也可以直接在该目录运行 `.venv\Scripts\python.exe -B desktop_agent_cli.py`。输入支持 UTF-8 JSON 文件或标准输入，输出是 UTF-8 JSON；失败时返回非零退出码及 `error`。

| op | 作用及字段 |
|---|---|
| `state` | 返回窗口 PID、版本、工程、场景、节拍、动作、未保存状态、未提交草稿、试演状态、撤销与重做可用性。 |
| `project.read`、`scene.read` | 读取内存中已提交的编辑，包含尚未保存的内容。`scene.read` 可指定 `scene`。 |
| `project.open` | 提供工程 JSON 的绝对路径 `path`。可从空窗口打开；当前有未保存修改时会返回原因。 |
| `select` | 用 `scene`、可选的 `beat`、`action` 切换当前选择；嵌套分支会随选择展开。 |
| `line.edit` | 编辑当前选中的台词，提供 `text`、`speaker` 中的一项或两项。 |
| `scene.apply` | 将 `scene.read` 返回的完整场景放进 `value`，编辑所需的字段后提交。同一场景 ID，包含演员、节拍、动作、选项分支和出口。保留其他字段。提交前走工程和路线校验，一次提交产生一条窗口撤销记录。 |
| `undo`、`redo` | 操作桌面窗口与作者共用的历史记录。 |
| `chapter.add`、`scene.add` | 提供 `title`，在当前章节或场景后新建，返回新选择，支持撤销。 |
| `save_as` | 提供 `path`，指向已有目录内全新的 JSON 绝对路径。沿用桌面版的校验和 PNG 文件保存流程。 |
| `save` | 按桌面 Ctrl+S 的规则，写回本次另存的副本。副本在外部被改动或移走时，改用 `save_as`。 |

所有改变窗口状态的命令都要带上**最近一次读取或成功修改返回的 `state.version`**。作者或另一个客户端改动之后，重新读取、核对当前内容再提交。窗口有未提交草稿、打开对话框或正在试演时，写入会返回原因。读取工程显示的是已记入编辑会话的内容，草稿状态单独在 `state.draft` 返回。

例如先用 `select` 选中一拍，再使用其回执里的最新版本：

```json
{"op":"line.edit","version":"这里填刚返回的版本","text":"这句来自另一个本机客户端。"}
```

外部修改立刻反映在桌面，作者可以按 Ctrl+Z 撤销。工程素材导入窗口、媒体播放及原生导出继续使用各自现有的入口。

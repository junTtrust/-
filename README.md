# 架构师实战任务提交

包含任务一方案、任务二源码与测试，以及本次 AI 协作的原始会话记录（脱敏导出）。

| 路径 | 内容 |
| --- | --- |
| task1/README.md | 内部工具需求评估最终方案 |
| task2/ | 可中断恢复的下载实现、本地测试、设计与运行说明 |
| ai-logs/ | 按时间顺序导出的用户/助手消息、工具调用与返回 |
| .github/workflows/test.yml | GitHub Actions 中运行完整本地 HTTP 测试 |
| tools/export_ai_log.py | 原始会话的可重复脱敏导出脚本 |
| tools/publish.sh | 使用已登录的 GitHub CLI 创建并推送 public 仓库 |

## 发布

需要已安装并登录 GitHub CLI（安装见 https://cli.github.com/）。在仓库根目录执行：

~~~bash
gh auth login
bash tools/publish.sh
~~~

默认创建 public 仓库 architect-practical-tasks，可通过脚本第一个参数指定其他名称。脚本不自动修改已有远端，也不发布未提交的改动。

## 任务二快速验证

Python 3.10+，仅标准库，支持 Linux / macOS：

~~~bash
cd task2
python3 -m unittest -v
~~~

运行下载：

~~~bash
python3 downloader.py 'https://example.com/file.bin' ./file.bin
~~~

网络中断或进程被终止后，使用相同参数再次运行即可恢复；无法确认资源版本或服务器不支持续传时安全重下。具体保证及边界见 [任务二说明](task2/README.md)。

## 验证状态

当前执行环境的无端口模式为 **37 项通过、1 项真实 TCP 测试跳过**。测试包含真实子进程 SIGKILL、文件互斥、协议异常及落盘故障注入。

完整 TCP 集成测试因本地端口限制和自动审批服务 503 尚未完成；真实机器重启/断电未测试。仓库提供 CI 配置，在 GitHub 上运行完整 HTTP 测试，但此处不预先声称 CI 已通过。

## AI 记录

[ai-logs/README.md](ai-logs/README.md) 说明来源、脱敏范围和导出时间。JSONL 保留原始消息与工具记录，Markdown 是便于阅读的消息视图，并非事后总结。

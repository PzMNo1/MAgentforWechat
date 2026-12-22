# Ciphertool 工程沙箱 worker

完整的 Ciphertool 前后端（聊天/生图/生视频/工程模式/计费/工具）在公开仓库：

<https://github.com/PzMNo1/PzMCiphertool>

本目录收录当前部署中使用的一组工程沙箱 worker 文件：

- `agentworker/run-engineering-job.js` — 启动 headless DSH agent 执行一个工程任务，输出进度与交付物。
- `agentworker/run-job.js` — 普通 agent job worker。
- `agentworker/sandbox-run.sh`、`Dockerfile.sandbox` — Docker 沙箱配置。
- `agentworker/install-engineering-runtime.sh` — DSH runtime/profile 安装脚本（用环境变量指定路径）。

把 `agentworker/` 内容放到 `PzMCiphertool` 的 `backendcipher/agentworker/`（保留原仓库其余文件），按 `docs/SETUP.md` 配置 DSH runtime 与模型 Key。上游 PzMCiphertool 的许可证请以其仓库为准。

# engineering-sandbox（共享工程沙箱）

`生文件` 的本地执行层：`daemon/engineering-sandbox-daemon.py` 监听本机文件队列，每个请求创建独立任务目录，再调用 `agentworker/sandbox-run.sh` 用 Docker 启动一次性沙箱，在沙箱中运行共享的 DSH headless worker，并回收交付物。

- `agentworker/run-engineering-job.js` — DSH headless worker；`freshRequest=true` / `source=wechat_group` 时每次从零开始，不继承历史。
- `agentworker/sandbox-run.sh`、`Dockerfile.sandbox` — Docker 沙箱配置（`engineering-sandbox:24.04`）。
- `agentworker/headless-profile/` — DSH headless profile（`deepseek-flash`，推理档 `max`）。
- `agentworker/install-engineering-runtime.sh` — 把 DSH runtime、headless profile 和 Python 交付物工具链安装到 `agentworker/runtime/`。
- `daemon/engineering-sandbox-daemon.py` — 文件队列 daemon；不需要开放 HTTP 端口。
- `daemon/engineering-sandbox.service` — systemd 示例。

部署步骤见仓库根目录 `README.md` 第 6 节。群 bot 只通过 `queue/` 写请求，无法直接接触 Docker；daemon 需要以有 Docker 权限的用户运行（示例为 `ubuntu`）。

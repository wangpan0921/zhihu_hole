# Buildfarm 与 Bazel 缓存实验

环境：Linux、Docker Engine 与 Compose、Bash、GNU coreutils（含 `timeout`）、Bazel **7.4.1**。示例使用原生 `genrule`，没有额外 Bazel 规则依赖。Worker 镜像中的 Bash、sleep、tr 是本实验的执行环境依赖；生产项目应配置正式工具链。每组构建最多等待 180 秒，防止错误的服务配置导致无限等待。

在本目录运行：

```bash
docker compose -p buildfarm-demo up -d
# 等待 worker 日志显示初始化完成后运行；通常需要数十秒。
docker compose -p buildfarm-demo logs --tail=80 server worker
bash run.sh
```

如果没有安装 Bazel，可以在 Linux x86_64 上单独下载固定版本（ARM64 请使用对应架构文件）：

```bash
mkdir -p .state
curl -fL -o .state/bazel https://github.com/bazelbuild/bazel/releases/download/7.4.1/bazel-7.4.1-linux-x86_64
curl -fL -o .state/bazel.sha256 https://github.com/bazelbuild/bazel/releases/download/7.4.1/bazel-7.4.1-linux-x86_64.sha256
# 校验摘要；上游摘要文件使用发布包原始文件名。
test "$(sha256sum .state/bazel | cut -d ' ' -f 1)" = "$(cut -d ' ' -f 1 .state/bazel.sha256)"
chmod +x .state/bazel
BAZEL="$PWD/.state/bazel" bash run.sh
```

六组依次验证：本地执行并上传、另一客户端命中、远程执行、另一客户端命中、改输入重新执行、改后再次命中。每组都使用不同 `--output_base`，禁用磁盘缓存和用户 bazelrc；实验输入含本次运行的唯一标识，保证重复运行仍可观察未命中。日志及 BEP/执行日志保留在 `.state/run-*/`。脚本同时检查进程摘要和输出内容，任何预期不符均非零退出。

## 已完成的实测

2026-12-09，Linux x86_64，Bazel 7.4.1 + Buildfarm 2.18.1 + Redis 7.2.4，六组全部通过；移除容器及临时远程缓存，重新启动全新服务后，六组再次全部通过。执行日志中的首轮目标 action 数据如下（摘要仅展示前 12 位）：

| 组别 | runner | cacheHit | action digest 前缀 | 退出码 |
| --- | --- | --- | --- | --- |
| 01 | local | false | `1aaae31dbe79` | 0 |
| 02 | remote cache hit | true | `1aaae31dbe79` | 0 |
| 03 | remote | false | `89a7d9d8c373` | 0 |
| 04 | remote cache hit | true | `89a7d9d8c373` | 0 |
| 05 | remote | false | `4f76ef9e280f` | 0 |
| 06 | remote cache hit | true | `4f76ef9e280f` | 0 |

相同输入的两个客户端拥有相同动作摘要；输入变化后摘要随之变化。上述证据来自执行日志，而不是单纯根据构建时间推断。每次脚本生成不同输入标识，因此你运行时的摘要不同是正常的。

此版本组合会输出 Bazel REAPI 2.0 被服务端列为 deprecated 的警告；本例的缓存与执行功能已通过验证，但这不代表完整功能兼容性认证。生产应选择并验证与服务端推荐协议能力匹配的客户端版本。

配置显式设置 `CONFIG_PATH`，因为镜像的同名环境变量优先于命令行路径；同时配置 `backplane.queues`，避免空队列配置造成任务无法正常调度。为了在非特权容器中执行可信教学命令，关闭了 `alwaysUseCgroups`，不能将这视为面向不可信代码的隔离方案。

`buildfarm-demo` 应专用于本实验；如已被其他工作使用，请选择其他 `-p` 项目名并保持后续命令一致。默认 gRPC 入口只绑定宿主机 `127.0.0.1:18980`，Redis 和 Worker 不发布宿主机端口。没有配置特权容器、宿主机网络或本地执行回退。

排障：

```bash
docker compose -p buildfarm-demo ps
docker compose -p buildfarm-demo logs --tail=100 server worker redis
```

容器启动不等于 Worker 就绪。没有 Worker 时即使只开 `--remote_cache` 也无法正常存取 CAS。远程失败应检查 Worker 的注册、`worker:8981` 内网连通性及镜像是否具备需要的命令，不要用本地执行回退掩盖问题。镜像下载失败属于网络/镜像源问题，需使用可访问且可信的来源，不要更换成未知内容的同名镜像。

实验完成后停止并移除本实验容器及专属网络：

```bash
docker compose -p buildfarm-demo down
```

本实验不持久化 Redis 或 Worker 数据；移除容器后不保证远程缓存仍在。本地 `.state/` 保留用于核对，不纳入 Git。运行脚本不会修改版本管理中的 `message.txt`，不会清空 Redis。

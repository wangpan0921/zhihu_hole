# Buildfarm 入门：让 Bazel 复用别人的构建结果

同一份代码，你的电脑刚编译完，CI 又编译一次，同事拉下来还要再编译一次。这些计算能不能共享？如果没有可复用的结果，能不能把构建任务直接交给一组公共机器？

Bazel 负责描述和组织构建，Buildfarm 则提供远程缓存与远程执行服务。前者解决“哪些事情要做”，后者提供“已经做过的结果”和“可以替你做事的机器”。本文用一个只有一个构建动作的小实验，把这两种能力分别跑一遍。

## 一、先区分三件容易混淆的事

| 机制 | 结果或执行发生在哪里 | 再次构建时的典型表现 |
| --- | --- | --- |
| 本地增量构建 | 当前 Bazel 本地状态 | 目标已是最新，无须重新执行动作 |
| 远程缓存 | 结果保存在共享服务，未命中时仍可本地执行 | `remote cache hit` |
| 远程执行 | Worker 执行动作，并缓存可缓存的成功结果 | 首次 `remote`，相同动作随后可命中缓存 |

只配置 `--remote_cache`，不会把编译任务派到远端；配置 `--remote_executor` 才会使用远程执行能力。远程执行本身也可以读取和写入远程缓存，不必为了复用结果再单独配置一个相同地址的缓存服务。

“第二次很快”不能证明远程缓存生效：可能只是本地没有任何事情需要做。后面的实验每一组使用独立 `--output_base`，禁用本地磁盘缓存和用户 bazelrc，模拟没有本地构建状态的另一位客户端。

## 二、Buildfarm 背后有哪些角色

一次构建通常包含多个 Action，例如编译一个源文件、链接一个程序，或者生成一个资源文件。Bazel 为这些动作准备命令、环境变量、输入文件树与执行平台等描述，再通过 Remote Execution API 与 Buildfarm 通信。

Buildfarm 的几个核心角色如下：

- **Server**：接收客户端的 gRPC 请求，提供缓存查询、内容传输和执行入口，并参与排队、调度及状态管理。
- **Worker**：提供内容存储，取回输入，在执行环境中运行动作，上传输出和执行结果。
- **Redis backplane**：共享 Worker 注册、队列、动作结果和内容位置等元数据。不要把它理解成装着全部编译产物的大硬盘。
- **CAS**：Content Addressable Storage，按内容摘要保存输入、输出以及命令、目录等对象。相同内容可以复用已有 blob。
- **AC**：Action Cache，记录动作摘要到 ActionResult 的映射，结果中包含输出文件的摘要等信息。

查到 AC 记录还不够，CAS 里必须能取到对应的输出内容。本文采用的分片配置中，CAS 存储由 Worker 提供，所以即使只想做远程缓存，也要启动 Worker。

### 角色关系图：谁接请求，谁存结果，谁真正执行

下面按本实验的三个服务容器画出关系。AC、CAS 是逻辑上的缓存能力，并不是还要额外启动的两个服务。

```mermaid
flowchart TB
    B["Bazel 客户端：分析构建、生成 Action"]
    subgraph BF["Buildfarm 集群"]
        S["Server：gRPC 入口、缓存查询、排队协调"]
        subgraph R["Redis backplane 容器"]
            AC["AC：动作摘要 → ActionResult"]
            Q["共享元数据：任务队列、Worker 注册、内容位置"]
        end
        subgraph W["Worker 容器"]
            E["执行能力：领取任务、运行命令"]
            C["CAS 存储：输入、输出等内容 blob"]
        end
    end
    B <-->|"Remote Execution API / gRPC"| S
    S <-->|"查询或更新动作结果"| AC
    S <-->|"入队、发现 Worker、查询状态与内容位置"| Q
    E <-->|"注册、领取任务、更新状态与内容位置"| Q
    E -->|"记录可缓存的执行结果"| AC
    S <-->|"代理内容上传与下载"| C
    E <-->|"读取输入、保存输出"| C
```

图中的连线表示职责与数据访问关系，不是严格的调用时序。Server 不运行构建命令，Worker 通过共享队列领取任务；Redis 主要保存元数据和动作结果，文件内容由 Worker 的 CAS 存储提供。

对照这张图，可以把两条主要路径串起来：

1. **缓存命中**：Bazel → Server → AC 查到动作结果 → 经 Server 从 Worker 的 CAS 取回输出。Worker 的存储能力仍然参与，但它的执行能力不需要再运行那条命令。
2. **远程执行未命中**：Bazel 经 Server 上传缺失输入到 CAS → Server 将任务入队 → Worker 领取并执行 → 输出写入 CAS、动作结果写入 AC → Bazel 经 Server 取得结果。后续相同动作即可走第一条路径。

如果只配置 `--remote_cache`，未命中时不会进入远程执行队列，而是由 Bazel 在本地执行，再上传结果。这也是后面两组实验要分别验证的区别。

缓存命中可以理解成：Bazel 构造出的“这次到底要做什么”的描述，与服务端已有结果相匹配。它并不是简单地按源文件名查找。输入内容、命令参数、声明的环境变量或执行平台发生变化，都可能改变动作摘要；遗漏在声明之外的依赖则可能导致错误复用。

## 三、准备一个最小实验

示例完整代码位于仓库的 `scripts/buildfarm_demo/`。验证组合固定为 **Bazel 7.4.1、Buildfarm 2.18.1、Redis 7.2.4**，使用 Linux 和 Docker Compose。固定版本是为了让示例可复现，并不表示其他版本无法使用。

没有使用 C++ 是有意的：编译器和链接器的远程工具链配置会掩盖第一次学习最重要的东西。这里用 `genrule` 把文本转成大写，仍然是一个真实的 Bazel Action，能完整走通 AC、CAS 和远程执行链路。`sleep 2` 仅用于让动作执行更容易观察，不是性能基准。

### 构建目标

创建 `WORKSPACE`：

```python
workspace(name = "buildfarm_cache_demo")
```

创建 `message.txt`：

```text
hello buildfarm
```

创建 `BUILD.bazel`：

```python
genrule(
    name = "hello",
    srcs = ["message.txt"],
    outs = ["hello.txt"],
    cmd = "sleep 2; LC_ALL=C tr '[:lower:]' '[:upper:]' < $(location message.txt) > $@",
)
```

这里明确声明了输入和输出。Worker 不会自动复制你的整个电脑，也不会自动获得本机安装的所有工具。这个规则用到的 shell、`sleep` 和 `tr` 必须存在于执行环境中。正式项目应把工具与平台约束纳入可复现的工具链设计。

### Buildfarm 配置

创建 `config.yml`：

```yaml
digestFunction: SHA256
prometheusPort: 0
backplane:
  redisUri: redis://redis:6379
  queues:
    - name: cpu
      allowUnmatched: true
      properties:
        - name: '*'
          value: '*'
server:
  name: shard
  port: 8980
worker:
  publicName: worker:8981
  port: 8981
  root: /tmp/worker
  executeStageWidth: 1
  sandboxSettings:
    alwaysUseCgroups: false
  dequeueMatchSettings:
    allowUnmatched: true
  storages:
    - type: FILESYSTEM
      path: cache
      maxSizeBytes: 268435456
```

`worker:8981` 是容器网络内其他组件可访问的 Worker 地址，不是宿主机上的 `localhost`。`executeStageWidth: 1` 让这个教学 Worker 一次执行一个动作。256 MiB CAS 仅适合小实验。`backplane.queues` 显式声明可接收本例任务的队列；不要省略它，否则可能出现任务卡在调度阶段，甚至在服务端看到类型转换异常。

创建 `compose.yml`：

```yaml
services:
  redis:
    image: redis:7.2.4
    command: ["redis-server", "--save", "", "--appendonly", "no"]
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 2s
      timeout: 2s
      retries: 30
  server:
    image: bazelbuild/buildfarm-server:2.18.1
    environment:
      CONFIG_PATH: /config/config.yml
    volumes:
      - ./config.yml:/config/config.yml:ro
    ports:
      - "127.0.0.1:18980:8980"
    depends_on:
      redis:
        condition: service_healthy
  worker:
    image: bazelbuild/buildfarm-worker:2.18.1
    environment:
      CONFIG_PATH: /config/config.yml
    volumes:
      - ./config.yml:/config/config.yml:ro
    depends_on:
      redis:
        condition: service_healthy
```

启动并查看日志：

```bash
docker compose -p buildfarm-demo up -d
docker compose -p buildfarm-demo logs --tail=80 server worker
```

容器进入 Running 不等于服务已经就绪，需等 Worker 完成初始化与注册。这个实验不使用特权容器，也不需要 host 网络；为此显式关闭了 Worker 默认启用的 cgroup 包装，仅适合执行本实验的可信命令。只有 Server 的 gRPC 入口发布到宿主机回环地址，Redis 和 Worker 留在 Compose 专属网络。

这里还有一个实测发现的配置细节：2.18.1 镜像内置了 `CONFIG_PATH`，而程序优先读取这个环境变量。只在容器 command 里传自己的 YAML 路径，会仍然加载内置配置，尝试连接 `localhost:6379`。因此 Compose 明确覆盖 `CONFIG_PATH`，不能省掉这一项。

## 四、先做远程缓存：算在本地，结果共享

在示例目录中，用 Bash 执行以下命令。`mktemp` 创建新的实验目录；保留 `state` 变量，在同一终端继续后面的步骤。

```bash
state="$(mktemp -d)"
common=(
  --enable_bzlmod=false
  --disk_cache=
  --action_env=PATH=/usr/bin:/bin
  --remote_instance_name=shard
  --remote_timeout=60
  --remote_download_outputs=all
  --color=no --curses=no
)

bazel --batch --ignore_all_rc_files --output_base="$state/client-a" build \
  "${common[@]}" \
  --remote_cache=grpc://127.0.0.1:18980 \
  --remote_upload_local_results=true \
  --spawn_strategy=standalone //:hello

cat bazel-bin/hello.txt
```

在一套新启动、没有该动作结果的服务上，第一次会本地执行，把输出上传到 CAS，并写入 AC。输出为 `HELLO BUILDFARM`。

接着换一份 Bazel 本地状态：

```bash
bazel --batch --ignore_all_rc_files --output_base="$state/client-b" build \
  "${common[@]}" \
  --remote_cache=grpc://127.0.0.1:18980 \
  --remote_upload_local_results=true \
  --spawn_strategy=standalone //:hello
```

这次应该看到 `1 remote cache hit`。客户端 B 没有 A 的本地动作缓存，输出来自共享的 Buildfarm。`--disk_cache=` 也排除了本地磁盘缓存的干扰。统一设置 `--action_env=PATH=/usr/bin:/bin`，避免客户端各自的 PATH 差异改变动作描述；两侧使用的同名工具仍需保持兼容。

## 五、再做远程执行：连第一次也交给 Worker

为了不复用前一步已经生成的结果，先改输入。这里只改示例文件：

```bash
printf 'hello remote execution\n' > message.txt

bazel --batch --ignore_all_rc_files --output_base="$state/client-c" build \
  "${common[@]}" \
  --remote_executor=grpc://127.0.0.1:18980 \
  --spawn_strategy=remote --remote_local_fallback=false //:hello

cat bazel-bin/hello.txt
```

在此前没有相同动作结果的前提下，摘要会出现 `1 remote`，输出为 `HELLO REMOTE EXECUTION`。此时输入通过 CAS 传输给 Worker，Worker 执行 shell 命令，再提交输出及动作结果。

`--spawn_strategy=remote` 配合 `--remote_local_fallback=false` 是为了让远程故障直接暴露，避免任务悄悄落回本地而被误判为远程执行成功。

再换一个本地状态目录：

```bash
bazel --batch --ignore_all_rc_files --output_base="$state/client-d" build \
  "${common[@]}" \
  --remote_executor=grpc://127.0.0.1:18980 \
  --spawn_strategy=remote --remote_local_fallback=false //:hello
```

这次应是 `1 remote cache hit`，不是再让 Worker 执行一次。接下来把输入改成 `changed input`，换新的 output base 再执行，会经历“重新远程执行 → 再次命中”的过程。

手工实验如果重复使用同样的输入，而服务端还保留对应结果，所谓“第一次”也可能命中缓存。不要据此误判。配套 `run.sh` 会在临时工作区中生成带本次运行唯一标识的输入，保证每轮都有可观察的未命中，不会通过清空 Redis 影响其他数据。

## 六、一键验证与实测结果

配套仓库提供六组自动检查。在示例目录运行：

```bash
bash run.sh
# 或指定 Bazel 二进制：
# BAZEL="$PWD/.state/bazel" bash run.sh
```

脚本每次构建都使用独立 output base，检查进程摘要和输出内容，并把普通日志、Build Event Protocol 日志及执行日志保存到 `.state/run-*/`。它不会改动版本管理中的 `message.txt`。

2026-12-09 在 Linux x86_64 上实测，六组全部通过；移除容器及临时远程缓存、重新启动全新服务后，六组再次全部通过。以下是构建日志中的实际结果：

| 组别 | 客户端行为 | 实测证据 |
| --- | --- | --- |
| 01 | 缓存未命中，本地执行并上传 | `1 local` |
| 02 | 新客户端获取相同结果 | `1 remote cache hit` |
| 03 | 更换输入，首次远程执行 | `1 remote` |
| 04 | 新客户端重复相同远程构建 | `1 remote cache hit` |
| 05 | 再改输入 | `1 remote` |
| 06 | 新客户端复用改后结果 | `1 remote cache hit` |

进一步核对执行日志，03 与 04 的动作摘要同为 `89a7d9d8c373…`；修改输入后，05 与 06 变为 `4f76ef9e280f…`。03、05 的 `runner` 是 `remote`、`cacheHit` 为 `false`；04、06 的 `runner` 是 `remote cache hit`、`cacheHit` 为 `true`。四次退出码均为 0，输出内容也逐次校验通过。这比“第二次更快”更能证明复用确实发生了。脚本每次生成不同输入标识，你运行时的摘要不会与这里相同。

实测中，Bazel 7.4.1 会提示其 REAPI 2.0 被服务端列为 deprecated；本例的缓存与执行功能仍全部通过。这个警告应保留在已知限制中，不能把单个示例通过说成所有协议功能完全兼容，生产需要另外验证客户端与服务端的推荐版本组合。

不要把摘要中的 `internal` 当成远程未生效：Bazel 还有不经过远程执行的内部动作。这个示例真正要观察的是唯一那个文本生成动作的 runner。

也不要用本实验宣称某个“加速倍数”。小动作的时间可能主要花在 Bazel 启动、加载与网络通信上；共享缓存的实际收益取决于动作耗时、命中率、传输量和并发规模。这里证明的是复用链路，而不是生产性能。

## 七、接入真实项目前要考虑什么

远程执行不是把客户端的所有绝对路径搬过去。编译器、SDK、系统库、CPU 架构和执行平台必须与规则的要求匹配。只在本机存在的工具、未声明的输入、依赖当前时间或网络的动作，都可能破坏可复现性。

缓存的生命周期也不是无限的：AC 可能过期，CAS 可能淘汰内容，Worker 下线可能导致部分内容不可用。客户端能否真正下载输出，比 Redis 中是否还能找到一条记录更重要。

生产环境还需要设置访问认证与加密、限制写缓存权限，并隔离不可信代码的执行环境。缓存写入者影响其他用户取得的结果；本地教学配置不能直接暴露到公网。

实验完成后，移除本实验的容器和网络：

```bash
docker compose -p buildfarm-demo down
```

这份配置没有持久化 Redis 和 Worker 数据，移除容器后不保证缓存保留。本地 `.state/` 留作核对，不纳入版本控制。不要在共享 Redis 上执行 `FLUSHDB` 来制造一次缓存未命中。

理解 Buildfarm 最有用的起点，是亲眼看见：一个新客户端并没有执行那条命令，却拿到了另一个客户端之前生成的文件；当输入变化时，它又会诚实地重新执行。远程缓存与远程执行的边界，就藏在这两次观察里。

## 参考资料

- [Buildfarm 官方 Quick Start](https://buildfarm.github.io/buildfarm/docs/quick_start/)
- [Buildfarm 2.18.1 官方容器启动脚本](https://github.com/buildfarm/buildfarm/blob/2.18.1/examples/bf-run)
- [Buildfarm 2.18.1 配置示例](https://github.com/buildfarm/buildfarm/blob/2.18.1/examples/config.yml)
- [Bazel 远程缓存文档](https://bazel.build/remote/caching)
- [Bazel 远程执行概览](https://bazel.build/remote/rbe)
- [Remote Execution API](https://github.com/bazelbuild/remote-apis)

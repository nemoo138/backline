# EvoBackline

EvoBackline 是一个解码请求运行库，Python 包名为 `backline-decoder-runtime`。例如，EvoDecode 把一批量子纠错测量整理成定长字节行，EvoBackline 把这些行交给 CPU 或 GPU 上的解码函数，再把预测送回提交方。输入帧的含义、模型权重和推理逻辑由应用掌握。

- **在一台 CPU 上**，解码函数可以直接读取调用方的连续内存。EvoBackline 每收到一批请求，就调用一次解码函数。调用方可以同步等结果，也可以先提交几批，再按提交顺序领取。
- **在 CPU 与 GPU 分居两台机器时**，可以让数据采集留在 CPU 节点，模型常驻 GPU 节点。连接和缓冲区在批次间复用，RDMA 网卡将输入写进远端显存，再把结果写回 CPU 输出数组。
- **在多节点集群里**，集群调度器分配节点和 GPU，应用决定哪批数据交给哪个 worker。EvoBackline 负责每条会话内的数据往返。一条跨机会话连接一个 CPU client 和一个 GPU worker。

<a id="试用本地回调"></a><a id="先运行无权重示例"></a><a id="接口与使用限制"></a>

<a id="本地回调示例"></a>

## 本地解码示例

在 Linux 和 Python 3.11 或更高版本的环境中，从仓库根目录安装并运行：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install ./packages/decoder-runtime
python -m backline_decoder_runtime.demo
```

看到 `PASS: two complete 25-byte requests` 表示两条请求都返回了预期结果。如果手上已有 0.8.0 wheel，安装命令可换为 `python -m pip install ./backline_decoder_runtime-0.8.0-py3-none-any.whl`。

## 按数据和模型的位置选择运行方式

| 数据在哪里 | 解码在哪里 | 如何运行 |
| --- | --- | --- |
| 本机 CPU | 同进程 CPU | 用 `DirectSession` 调 Python 或原生批量函数。要验证本机 RDMA 收发时，使用 `RdmaSession`。 |
| 本机 CPU | 同机 GPU | 用 `LocalGpuTransport` 传入 在 GPU 上执行计算的 C++ 函数，可选 CUDA/HIP 拷贝或 RDMA 显存直写。 |
| CPU 节点 | 一台远端 GPU 节点 | 用 `RemoteGpuClient` 和 `RemoteGpuWorker` 建立会话，同一连接连续处理多批。 |
| 一个数据源 | 多台 GPU 节点 | 应用给每个 worker 建一条独立会话，并发派发可独立处理的批次。 |
| 分散在多个作业中的数据 | 各作业自己的 CPU 或 GPU | 由调度器启动多个独立作业，每个作业运行一个本地实例、写各自的结果。 |

### 单机 CPU：同步取结果，或先提交后领取

下面的解码函数 `predict` 取每条请求首字节的最低位。每条请求 2 字节，所以 `bytes([3, 9, 4, 8])` 包含两条请求，预测依次为 `1` 和 `0`。接入模型时，将 `predict` 换成自己的批量推理函数即可。

```python
from backline_decoder_runtime import DirectSession

def predict(data, count):
    return [data[2 * i] & 1 for i in range(count)]

with DirectSession(predict, request_size=2, queue_depth=2) as session:
    assert session.call(bytes([3, 9, 4, 8])) == [1, 0]

    session.submit(bytes([3, 9]))
    session.submit(bytes([4, 8]))
    assert session.collect() == [1]
    assert session.collect() == [0]
```

`queue_depth=2` 表示最多容纳两条尚未领取的请求。每个会话由一个工作线程按顺序处理异步批次。提交可修改的缓冲区后，等对应的 `collect()` 返回再复用它。[接入 Python 或 C/C++ 解码函数](packages/decoder-runtime/README.md#在-python-中接入应用)

### 单机设备：验证本机 CPU 间 RDMA，或把计算交给本机 GPU

按设备条件选择一条命令。RDMA 示例中的设备名、端口和 GID 索引需换成本机活动端口的值，可用 `ibv_devinfo` 和 `show_gids` 查看。

```bash
# 两个 CPU 端点经本机 RDMA 设备收发，需要 C++20 编译器和 libibverbs 开发文件
python -m backline_decoder_runtime.rdma_echo --device rxe0 --port 1 --gid-index 0

# CPU 与本机 GPU 通过 CUDA/HIP 拷贝收发，需要 NumPy、PyTorch 和 nvcc 或 hipcc
python -m backline_decoder_runtime.local_gpu_echo --transport direct_pointer --device 0

# CPU 与本机 GPU 通过网卡直写显存，还需要支持显存注册的驱动和 RDMA 开发环境
python -m backline_decoder_runtime.local_gpu_echo --transport rdma_vram --device 0 --nic mlx5_0 --port 1 --gid-index 3
```

CPU 示例逐批核对回传字节。GPU 示例在显存中对输入做异或，再在 CPU 上核对结果。[本机 RDMA 配置](packages/decoder-runtime/README.md#tier-2-rdma) · [本机 GPU 计算函数和缓冲区](packages/decoder-runtime/README.md#local-gpu)

### 一台 CPU 节点向一台 GPU 节点提交

先通过集群调度器取得节点。两端安装同一版本的 SDK、C 编译器及 libibverbs 开发文件，两端的活动 RoCE 端口要互通。GPU 节点还需要匹配的 PyTorch 和支持显存注册的驱动。

若集群允许在已分配节点间使用 SSH，在 **CPU 节点**的 Bash 中运行下例。把 `gpu-a`、远端 Python 路径、两端网卡及 GID 索引换成实际值。SSH 启动 worker 并交换连接参数，请求与回包走 RoCE。

```bash
check_worker() {
    python -m backline_decoder_runtime.remote_gpu_echo client \
        --nic mlx5_1 --port 1 --gid-index 5 --reply-size 1 -- \
        ssh -T "$1" /path/to/venv/bin/python -u -m backline_decoder_runtime.remote_gpu_echo worker \
        --nic "$2" --port 1 --gid-index "$3" --device 0 --reply-size 1
}
check_worker gpu-a mlx5_0 3
```

成功时显示 `PASS CPU -> remote GPU -> CPU: 1, 16, 32, 3 rows (102 input, 1 reply bytes/row)`。接入模型时，GPU 端加载一次权重，收到一批请求时，`worker.serve(compute)` 调用 `compute` 将预测写入输出张量。CPU 端填输入数组，执行 `client.call(count)`，返回后读取前 `count * reply_size` 字节，全部批次完成后调用 `client.finish()`。[两端完整 Python 示例](packages/decoder-runtime/README.md#remote-gpu)

### 多台 GPU：并行分批，或分别运行独立实验

**同一个数据源，多个 worker。** 假设已经分配 `gpu-a` 和 `gpu-b`，可在 CPU 节点复用上面的 Bash 函数，并行验证两条连接。每个命令启动一对独立的 client 和 worker，分别核对自己的回包：

```bash
check_worker gpu-a mlx5_0 3 &
pid_a=$!
check_worker gpu-b mlx5_0 3 &
pid_b=$!
status=0
wait "$pid_a" || status=1
wait "$pid_b" || status=1
test "$status" -eq 0
```

在实际推理中，例如 64 条独立请求、每批最多 32 条，应用可让两个提交进程分别持有一条连接。第一个发送第 0–31 条，第二个同时发送第 32–63 条。应用记录每批的起始位置，把各自的预测填回对应区间，即使第二批先完成也能恢复输入顺序。每条连接复用自己的输入、输出缓冲区，一次处理一批。

**多组独立实验。** 如果两次回放分别读取数据集 A、B，可让集群调度器分配两个作业：作业 A 在节点 A 加载模型、读取 A、写结果 A；作业 B 在节点 B 对数据 B 执行相同流程。每个作业都可以直接复用前面的单机示例，两组数据各自在本节点完成解码。

<a id="接入-evodecode"></a><a id="与-evodecode-的分工"></a><a id="结构与调用流程"></a><a id="仓库内容"></a><a id="开发与验证"></a>

接入 EvoDecode 时，按该版本的 `backline` 可选依赖选择配套 wheel。[EvoDecode 部署手册](https://github.com/qhub-cn/evo-decode/blob/main/docs/user/deployment.md)

## 维护与验证

[开发者指南](docs/developer.md)说明源码、会话和构建验收。[Agent 工作指南](AGENTS.md)给出按组件选择修改位置和检查命令的约定。

## 上游来源与许可

本项目基于 [PennyLaneAI/backline](https://github.com/PennyLaneAI/backline)。
本 fork 为 EvoDecode 维护的共享包不代表上游官方发布。
上游论文的作者、标题和引用信息见 [CITATION.cff](CITATION.cff)。

代码遵循 [Apache License 2.0](LICENSE)。共享包的来源说明见
[NOTICE](packages/decoder-runtime/src/backline_decoder_runtime/NOTICE)。

AMD、AMD Ryzen、AMD Ryzen Threadripper、AMD Instinct、AMD ROCm、Radeon、Versal 和
Xilinx 是 Advanced Micro Devices, Inc. 的商标。

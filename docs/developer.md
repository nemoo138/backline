# 维护 EvoBackline runtime

## Tier 1 同进程 CPU

`DirectSession` 在 `packages/decoder-runtime/src/backline_decoder_runtime/direct.py`。同步调用直接借用上游的连续内存，异步调用使用单个解码线程并保留输入所有者。EvoDecode 负责测量和模型调用。

## 从请求到预测

EvoDecode 将输入整理成连续的定长请求行，并提供解码回调。使用本机 CPU 时，两种会话共用提交与领取接口。

| 入口 | 请求如何交给回调 | 如何领取预测 |
| --- | --- | --- |
| [DirectSession](../packages/decoder-runtime/src/backline_decoder_runtime/direct.py) | 回调读取原缓冲区的只读视图和请求条数 | `call` 直接返回回调结果。使用 `submit` 时按提交顺序 `collect`。 |
| [RdmaSession](../packages/decoder-runtime/src/backline_decoder_runtime/rdma.py) | 将整批请求经本机 RDMA 设备写到接收端，回调读取数据快照 | 将整批回包写回发送端，`call` 或 `collect` 返回结果字节。 |

[本地示例](../packages/decoder-runtime/src/backline_decoder_runtime/demo.py)以两次提交演示领取顺序。[SDK 指南](../packages/decoder-runtime/README.md)给出回调签名和 CPU/GPU 接口。

## 日常开发

开发者可在两项目共用的开发环境中执行：

```bash
python -m pip install --no-deps --no-build-isolation -e ./packages/decoder-runtime
```

源码修改即可被新的 Python 进程使用；已编译原生库在下一次运行时重新生成。
不要把开发环境的 editable 路径作为用户安装依赖。

## 本机 CPU 与 GPU 的 C++ 传输

[SDK 指南](../packages/decoder-runtime/README.md#local-gpu)给出两种构造方式和可执行的 echo 命令。BW200 和 A100 的样例均由 `DirectSession.from_native()` 调用同一份 C++ 回调代码。

在 `bw60` 的 BW200 上，原型使用每行 102 字节、每轮 5,000 行，预热后交替测量 4 轮并取中位数。每次只执行一个批次，锁页主机缓冲区和显存预先分配。两条路径执行相同的逐字节异或，结果返回 CPU 后逐字节核对。单条往返计时覆盖 SDK 调用至 CPU 取得完整回包，批量均摊耗时按整轮总时间除以 5,000 计算。

| 原型传输路径 | 单条往返 | 16 条一批的均摊耗时 | 32 条一批的均摊耗时 | 32 条一批的吞吐量 |
| --- | ---: | ---: | ---: | ---: |
| 直接指针和 HIP 拷贝 | 55.69 µs | 3.67 µs/条 | 1.85 µs/条 | 539,331 条/秒 |
| RDMA 显存直写 | 46.46 µs | 3.09 µs/条 | 1.56 µs/条 | 641,072 条/秒 |

SDK 0.6.0 wheel 的正确性验收使用 1、16、32、3 行。BW200 的 HIP 拷贝和 `mlx5_0` 显存直写均通过；A100-SXM4-80GB 的 CUDA 拷贝通过，测试容器无法枚举 verbs 设备，A100 的 RDMA 显存直写有待硬件验证。设置 `BACKLINE_TEST_LOCAL_GPU=1` 可在回归测试中运行本机 GPU 检查，设置 `BACKLINE_TEST_RDMA_DEVICE` 同时启用显存直写；端口和 GID 通过 `BACKLINE_TEST_RDMA_PORT`、`BACKLINE_TEST_RDMA_GID_INDEX` 选择。

## 跨机 CPU 与 GPU

SDK 0.7.0 的 [跨机接口和复现命令](../packages/decoder-runtime/README.md#remote-gpu) 使用两个独立进程。CPU 端调用 `RemoteGpuClient.call(count)`，GPU 端在 `RemoteGpuWorker.serve(compute)` 内处理有效张量。两者共用 `remote_gpu.py` 的握手和生命周期，以及 `remote_verbs.c` 的队列对和内存注册。输入和回包各做一次带立即数的 RDMA 写，结束时使用零载荷通知并等待对端确认。两端各自注销内存。

同一个 0.7.0 wheel 在 `login-rs3`（CPU，`mlx5_1`，端口 1，GID 索引 5）与 `bw60`（BW200，设备 0，`mlx5_0`，端口 1，GID 索引 3）之间通过双向 RoCE 硬件验证。每条输入 102 字节，每条分别回传 102 字节、1 字节。两组各跑 1、16、32、3 条，CPU 核对异或结果和输出数组尾部，两端正常结束。该验证覆盖 BW200，跨机 A100 仍待验证。

## 构建与验收

从仓库根目录构建候选包，安装到用于测试的虚拟环境。

```bash
python -m pip wheel --no-deps ./packages/decoder-runtime --wheel-dir ./dist
python -m pip install --force-reinstall --no-deps ./dist/backline_decoder_runtime-0.8.0-py3-none-any.whl
python -m unittest discover -s packages/decoder-runtime/tests -v
python -m backline_decoder_runtime.demo
python -m backline_decoder_runtime.demo --echo
python demos/demo_decoder_callback.py
```

会话测试覆盖批次顺序、缓冲区生命周期、回调和传输错误。跨库验收使用候选 wheel 在采用会话接口的 EvoDecode 上运行回放。

## 版本与发布

当前 runtime 版本为 `0.8.0`。在 EvoDecode 中安装时，使用其 `backline` 可选依赖指定的版本。
发布时在你自己的 Backline fork 中审核、提交、测试，再按 Git 规范创建语义化版本
附注 tag，并把 wheel 和 SHA256 上传到对应 Release。不要使用官方项目的发布地址
冒充自己的包，也不要覆盖已经发布的同版本文件。

共享代码有修改时，更新本仓库包版本并测试；EvoDecode 更新 optional dependency、
CPU 清单及安装脚本中的期望版本，安装新的 wheel 后运行集成测试。涉及协议变化时
需要同时更新调用方，不能只改版本号。

源码继承 Apache-2.0 许可，见 [LICENSE](../packages/decoder-runtime/LICENSE) 和包内 [NOTICE](../packages/decoder-runtime/src/backline_decoder_runtime/NOTICE)。

[构建元数据](../packages/decoder-runtime/pyproject.toml) · [本机回调测试](../packages/decoder-runtime/tests/test_direct.py) · [RDMA 测试](../packages/decoder-runtime/tests/test_rdma.py)

## 历史验证（2026-09-28）

0.1.0 wheel 已构建并供两个项目安装。包协议测试 3 项、Backline 原演示适配测试
12 项、EvoDecode CPU 集成测试 26 项通过。错误版本 wheel 会在创建环境前被
EvoDecode 安装脚本拒绝。wheel 尚未上传；正式发布应从干净源码构建，保留 SHA256。

两个独立安装包在仓库外完成 32-shot CPU 示例，pip check 通过。

# 维护 EvoBackline runtime

## Tier 1 同进程 CPU

`DirectSession` 在 `packages/decoder-runtime/src/backline_decoder_runtime/direct.py`。同步调用直接借用上游的连续内存，异步调用使用单个解码线程并保留输入所有者。EvoDecode 负责测量和模型调用。

## 旧分片协议

| 执行顺序 | 文件和入口 | 输入与输出 |
| --- | --- | --- |
| 1. 编译 | [build.py](../packages/decoder-runtime/src/backline_decoder_runtime/build.py) · `build_coprocessor` | 使用包内的 C++ 源码和调用方提供的路径生成共享库，返回绝对路径。 |
| 2. 绑定 | [native_callback.py](../packages/decoder-runtime/src/backline_decoder_runtime/native_callback.py) · `NativeCallback.__enter__` | 把 Python 函数注册到库句柄。旧适配器可指定请求长 25 字节、队列深度 2。 |
| 3. 提交 | [demo.py](../packages/decoder-runtime/src/backline_decoder_runtime/demo.py) · `main` | Tier 1 示例直接提交完整缓冲区；旧 ABI 可参见 test_protocol.py。 |
| 4. 执行 | [coprocessor.cpp](../packages/decoder-runtime/src/backline_decoder_runtime/coprocessor.cpp) · `work` | 原生线程按入队顺序取任务，经 `NativeCallback._invoke` 将原始字节交给应用函数，按编号保存返回值。 |
| 5. 领取与关闭 | `demo.main`、`NativeCallback.__exit__` | 按编号领取结果。退出时原生库等待队列中的工作结束，清除状态并解除回调绑定。 |

默认 C 入口为 `evodecode_coprocessor`，`CALLBACK` 声明 ctypes 签名。同一进程中每个会话使用独立库路径和入口符号。把同一名称传给 `build_coprocessor(..., entry_symbol=name)` 和对应的 `CoprocessorFunction`。回调异常可从 `binding.error` 查看，应用负责进程超时和模型资源释放。

## 与 EvoDecode 的分工

| 工作 | 维护位置 |
| --- | --- |
| 原生请求分片重组、有界任务队列、结果收集 | 本仓库的 `packages/decoder-runtime/` |
| Python 回调注册、错误记录和退出清理 | 本仓库的 `packages/decoder-runtime/` |
| Controller/Coprocessor 配置及实际传输执行 | PennyLane/Catalyst；本仓库保留演示和构建配置 |
| 帧格式、输入转换、回放和实时数据生成 | EvoDecode |
| AQ2/Ising 模型构造、权重加载、CPU/GPU 推理 | EvoDecode |
| 实验配置、预测对比和结果报告 | EvoDecode |

共享包接收字节数据，调用应用绑定的 Python 函数或共享库导出的原生批量函数，逐条回调返回一个二值预测，批量回调按输入顺序为每条请求返回一个二值预测。
它不解释数据对应哪种模型，也不决定模型如何分块推理。
旧的 EvoDecode 专用演示和模型适配器已经移除，本仓库不分发模型权重或本地实验结果。

## 结构与调用流程

![EvoBackline 架构与请求生命周期](../assets/evobackline-architecture.png)

[查看高清原图](../assets/evobackline-architecture.png)。上图展示旧版 EvoDecode 的本地
`memcpy` 接入：Controller 发送数据，共享包重组分片、排队并调用 EvoDecode 的
`predict` 回调，完成后按请求编号取回结果。CPU Coprocessor 承接回调，AQ2 的
张量计算仍在 GPU 上执行；权重和 RT 跨块状态由 EvoDecode 管理。

图示省略了返回路径上的工作线程和传输层细节。传输分片每次携带 8 字节，
与模型的帧块不同；RT 中间块返回的 0 是占位确认，最终块才返回 shot 预测。
本地无权重示例直接调用 C 入口；RDMA/FPGA 属于另行配置的上游硬件演示。

## 仓库内容

| 路径 | 用途 |
| --- | --- |
| [`packages/decoder-runtime/`](../packages/decoder-runtime/README.md) | 本分支维护的共享运行包及协议测试 |
| [`demos/demo_decoder_callback.py`](../demos/demo_decoder_callback.py) | 不依赖模型的本地回调示例 |
| [`demos/`](../demos/README.md) | 保留的上游 CPU、GPU、RDMA 和 FPGA 演示 |
| [`config/xbuild/`](../config/xbuild/README.md) | 上游构建系统与目标机器配置 |
| [`config/machines.toml`](../config/machines.toml) | 硬件演示使用的机器配置 |
| [`benchmarks/`](../benchmarks/README.md) | 上游测量程序与使用说明 |
| `data/`、`assets/` | 上游实验数据及配图 |
| `scripts/` | 演示与测量辅助脚本 |

运行硬件演示时，按 [`INSTALL.md`](../INSTALL.md) 准备对应的
PennyLane/Catalyst、网络和设备，再按[演示说明](../demos/README.md)执行。
这些依赖与上面的独立回调示例不同。
上游论文中的延迟测量属于其指定硬件和实验条件，不作为本分支或 EvoDecode 模型的性能承诺。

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
python -m pip wheel --no-deps --no-build-isolation ./packages/decoder-runtime --wheel-dir ./dist
python -m pip install --force-reinstall --no-deps ./dist/backline_decoder_runtime-0.7.0-py3-none-any.whl
python -m unittest discover -s packages/decoder-runtime/tests -v
python -m backline_decoder_runtime.demo
python demos/demo_decoder_callback.py
```

修改 xbuild 时按[子目录规则](../config/xbuild/AGENTS.md)验证相应目标。协议测试覆盖分片、队列、回调错误与清理；在支持 Backline 的 PennyLane/Catalyst 环境中设置 `BACKLINE_TEST_QJIT=1` 可一并验证编译交换；跨库验证还要在 EvoDecode 运行 SDK 回放。

## 版本与发布

当前 runtime 版本为 `0.7.0`。在 EvoDecode 中安装时，使用其 `backline` 可选依赖指定的版本。
发布时在你自己的 Backline fork 中审核、提交、测试，再按 Git 规范创建语义化版本
附注 tag，并把 wheel 和 SHA256 上传到对应 Release。不要使用官方项目的发布地址
冒充自己的包，也不要覆盖已经发布的同版本文件。

共享代码有修改时，更新本仓库包版本并测试；EvoDecode 更新 optional dependency、
CPU 清单及安装脚本中的期望版本，安装新的 wheel 后运行集成测试。涉及协议变化时
需要同时更新调用方，不能只改版本号。

`tests/test_protocol.py` 和 `tests/test_adapter.py` 验证分片、ABI、会话入口符号及其命名、队列容量、shot ID、回调错误、线程与清理。EvoDecode 保留自己的集成测试。
源码继承 Apache-2.0 许可，见 [LICENSE](../packages/decoder-runtime/LICENSE) 和包内 [NOTICE](../packages/decoder-runtime/src/backline_decoder_runtime/NOTICE)。

[构建元数据](../packages/decoder-runtime/pyproject.toml) · [协议测试](../packages/decoder-runtime/tests/test_protocol.py) · [回调测试](../packages/decoder-runtime/tests/test_adapter.py)

## 历史验证（2026-09-28）

0.1.0 wheel 已构建并供两个项目安装。包协议测试 3 项、Backline 原演示适配测试
12 项、EvoDecode CPU 集成测试 26 项通过。错误版本 wheel 会在创建环境前被
EvoDecode 安装脚本拒绝。wheel 尚未上传；正式发布应从干净源码构建，保留 SHA256。

Backline 构建检查：`make check` 通过；补齐系统 rsync 后，`make test` 为 169 通过、0 失败、2 跳过（非 macOS 无法测 Mach-O；本机有 clang，无法模拟缺失工具链）。两个独立安装包在仓库外完成 32-shot CPU 示例，pip check 通过。

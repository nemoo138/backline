# backline-decoder-runtime 用户指南

Tier 1 使用同一进程的连续字节缓冲区。同步调用在当前线程执行，批量提交由每个会话自己的解码线程顺序执行。

<a id="构建与安装"></a><a id="运行第一个回调"></a>

## 在 Python 中接入应用

```python
from backline_decoder_runtime import DirectSession

def predict(data, count):
    return [data[i * 102] & 1 for i in range(count)]

with DirectSession(predict, request_size=102, queue_depth=32) as session:
    predictions = session.call(bytes(102))
    session.submit(bytes(16 * 102))
    predictions = session.collect()
```

回调收到指向原缓冲区的只读 `memoryview` 和条数，返回值原样交给调用方。输入必须连续，长度必须是单条宽度的整数倍。使用单个生产者，按 FIFO 领取。领取前保持输入内容稳定；队列深度以条为单位，满时先领取。回调异常在同步调用或领取时传播。

对于实现 `int fn(const void *rows, size_t count, uint8_t *out)` 的 C/C++ 解码器，用 `DirectSession.from_native(library, symbol, request_size=..., queue_depth=...)` 创建会话。此适配器使用 NumPy 取得原地址，分配每条一个字节的结果。运行 `python -m backline_decoder_runtime.demo --echo` 可验证原生入口（需要 NumPy 和 C++20 编译器）。

<a id="tier-2-rdma"></a>

## 本地 CPU 间的 RDMA

安装本包、C++20 编译器、verbs 开发头文件和 `libibverbs.so.1`。第一次打开会话时会编译 C++ 桥接库。用 `ibv_devinfo -l` 查看当前进程可用的设备，选择活动端口。RoCE 需要选择该端口上有效的 GID 索引，可用 `show_gids` 查看。设备名和索引按实际环境替换。

```bash
python -m backline_decoder_runtime.rdma_echo --device rxe0 --port 1 --gid-index 0
```

`RdmaSession(callback, device=..., port=1, gid_index=0, request_size=102, reply_size=1, queue_depth=32)` 支持与 Tier 1 相同的 `call`、`submit` 和 `collect`。回调读取整批连续字节并返回每行固定长度的连续字节，调用方收到 `bytes`。每个会话在同一进程内建立两个 RC 队列对、注册两块暂存内存并直接交换连接参数。每批请求和回包各用一次带立即数的 RDMA 写入。回调和领取者收到独立的数据快照，下一批可以复用注册内存。一个工作线程依次传输每批；队列深度限制尚未领取的行数。设备或写入失败时向调用方报告错误。

底层队列对、内存注册和完成通知参考上游 Catalyst 的 [RC 传输实现](https://github.com/PennyLaneAI/catalyst/tree/94ba0839ce21d695fae1ca93e4e175a71344708f/runtime/lib/transport/rdma/common)。SDK 自行连接本进程的两个端点，使用自己的请求和回包格式。

## 旧 Catalyst 通道的批量回调和编译内交换

在队列深度 32、每批最多 16 条、每条 720 字节的回放中，可以这样绑定批量解码器：

```python
import numpy as np
from backline_decoder_runtime import NativeBatchCallback, build_exchange

def decode_batch(data, count):
    rows = np.frombuffer(data, dtype=np.uint8).reshape(count, 720)
    return model_predict(rows)  # 按输入顺序返回 count 个整数 0 或 1

exchange = build_exchange(device, request_size=720, exchange_size=16)
with NativeBatchCallback(bridge, decode_batch, request_size=720,
                         queue_depth=32, batch_size=16) as binding:
    # 先用现有提交接口发送编号 0 至 31，这些结果占用 32 个槽。
    for shot in range(32):
        if np.asarray(submit(rows[shot], np.uint64(shot))).item():
            raise RuntimeError(f"Backline submit failed for {shot}")
    # 同一个编译调用依次领取 0 至 15，并逐个补入 32 至 47。
    reply = np.asarray(exchange(rows[32:48], np.uint64(0), np.uint64(32))).ravel()
    if reply[-1]:
        raise RuntimeError(binding.error or "Backline exchange failed")
    predictions = reply[:-1].tolist()
    for shot in range(16, 48):
        value, status = np.asarray(collect(np.uint64(shot))).ravel()
        if status:
            raise RuntimeError(binding.error or f"Backline collect failed for {shot}")
        predictions.append(int(value))
```

本地 CPU 的 memcpy 控制器会在创建 `exchange` 时自动构建分片适配器。每次调用共用一个 8 字节回复缓冲区，逐片提交并检查回复。行宽能被 8 整除时直接读取输入矩阵，其他行宽先在每行末尾补零。

示例中的 `rows` 是调用方的 48×720 uint8 输入。调用方提供
`model_predict`、原生库 `bridge`、连接该库的双线 Backline 设备 `device` 和提交、领取函数。
`build_exchange` 需要支持 Backline 的 PennyLane/Catalyst 和 JAX 64 位整数。
`exchange_size` 决定一次编译调用处理几对请求，`batch_size` 决定原生工作线程一次交给模型几条。
每个分片仍传 8 字节。队列预填后按先领后交的顺序复用槽位，最后一组可用逐条领取和提交收尾。

工作线程按 FIFO 合批。领取尚在队列中的请求或关闭绑定时，线程可处理不足一批的请求。
每批共享一次解码起止时间，`binding.calls` 按请求保留输入和预测。批量函数抛出异常、
返回的数量有误或含非法预测时，该批每条领取均返回错误。编译交换末位汇总整组协议错误，
出现错误时结束该会话，部分提交可能已生效。

<a id="两个仓库如何使用"></a><a id="职责边界"></a>

## 在 EvoDecode 中部署

按所用 EvoDecode 版本的 `backline` 可选依赖选择 runtime wheel。配套的部署手册给出了两个 wheel 的安装命令、同一会话连续回放两批的示例，以及实时测量示例。输入帧、模型权重和 `Deployment` 参数均由 EvoDecode 管理。[EvoDecode 部署手册](https://github.com/qhub-cn/evo-decode/blob/main/docs/user/deployment.md)

<a id="日常开发"></a><a id="版本与发布"></a><a id="本次验证2026-09-28"></a>

## C++ 批量回调

运行本地队列 echo，工作线程在 C++ 中读取每条 8 字节请求首字节的最低位，按编号返回 0 或 1。

```bash
python -m backline_decoder_runtime.demo --echo
```

在会话初始化时注册应用共享库导出的 C 函数。工作线程把一批连续的输入行和已有的输出缓冲区直接交给该函数。每行宽度由会话的 `request_size` 约定，指针在本次回调期间有效。

```cpp
extern "C" int predict_batch(const void *input, std::size_t count, unsigned char *output);
```

函数按输入顺序向 `output` 写入 `count` 个字节，每字节为 0 或 1。返回 0 表示成功，返回非零使整批在领取时报告错误。Python 仅负责加载共享库、绑定与关闭会话。

```python
import ctypes
from backline_decoder_runtime import CompiledBatchCallback

decoder = ctypes.CDLL("/path/to/decoder.so")
with CompiledBatchCallback(bridge, decoder, "predict_batch", request_size=720,
                           queue_depth=32, batch_size=16):
    run_pipeline()  # 在此提交请求并按编号领取结果
```

需要 Python 模型及逐条审计时，可传入 `NativeBatchCallback(..., defer_audit=True)`。工作线程保存整批数据与回调计时，调用方读取 `binding.calls` 时展开逐条记录。一次回放完成后读取可避开计时区间。

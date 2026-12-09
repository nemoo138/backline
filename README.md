# EvoBackline

EvoBackline 提供 `backline-decoder-runtime`。Tier 1 在同一进程内直接将连续缓冲区交给回调。Tier 2 通过本机 verbs 设备在两个 CPU 端点之间收发整批数据。EvoDecode 可选择其中任一通道提交回放数据和实时测量结果。

<a id="试用本地回调"></a><a id="先运行无权重示例"></a><a id="接口与使用限制"></a>

## 本地回调示例

使用 Linux 和 Python 3.11 或更高版本。

从仓库根目录安装并运行：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install ./packages/decoder-runtime
python -m backline_decoder_runtime.demo
```

```text
PASS: two complete 25-byte requests
```

示例从原缓冲区读取两条完整请求，按提交顺序领取预测。

<a id="接入-evodecode"></a>

| 接下来想做什么 | 从哪里开始 |
| --- | --- |
| 从一台服务器的 CPU 直接读写另一台服务器的 GPU 显存 | [跨机 GPU 会话与硬件校验](packages/decoder-runtime/README.md#remote-gpu) |
| 本机 CPU 与 GPU 之间传输数据 | [直接指针与 RDMA 显存直写](packages/decoder-runtime/README.md#local-gpu) |
| 验证本机 RDMA 设备 | [运行 Tier 2 echo](packages/decoder-runtime/README.md#tier-2-rdma) |
| 换成自己的 Python 回调 | [回调的输入、返回值和异常](packages/decoder-runtime/README.md#在-python-中接入应用) |
| 用 EvoDecode 回放已有帧或实时测量 | [EvoDecode 部署手册](https://github.com/qhub-cn/evo-decode/blob/main/docs/user/deployment.md) |
| 在本机运行 Steane 解码电路 | [硬件演示 1（CPU）](INSTALL.md#from-wheel)，使用 PennyLane 和 Catalyst |
| 复现论文中的往返延迟 | [读取归档样本](data/README.md#read-one-recorded-round-trip)或[采集新数据](benchmarks/README.md) |

<a id="与-evodecode-的分工"></a><a id="结构与调用流程"></a><a id="仓库内容"></a><a id="开发与验证"></a>

## 维护与验证

[开发者指南](docs/developer.md)说明源码、会话和构建验收。[Agent 工作指南](AGENTS.md)给出按组件选择修改位置和检查命令的约定。

## 上游来源与许可

本项目基于 [PennyLaneAI/backline](https://github.com/PennyLaneAI/backline)。
本 fork 为 EvoDecode 维护的共享包不代表上游官方发布。
保留的上游演示与测量资料对应论文：
*Python in the front, party in the Backline: compiling quantum workloads across CPUs, GPUs, and FPGAs*。
使用这些研究成果时请保留相应引用：

```bibtex
@misc{lee2026,
  title={Python in the front, party in the Backline: compiling quantum workloads across CPUs, GPUs, and FPGAs},
  author={Joseph K. L. Lee and Mehrdad Malekmohammadi and Hong-Sheng Zheng and Shuli Shu and Cheick Doumbia and Kalman Szenes and Mehran Zamani Abnili and Thomas Ainsworth and Matthew Seymour and Thomas Germain and Leonhard Neuhaus and Josh Izaac and Lee J. O'Riordan},
  year={2026},
  eprint={2609.09270},
  archivePrefix={arXiv},
  primaryClass={quant-ph},
  url={https://arxiv.org/abs/2609.09270},
}
```

代码遵循 [Apache License 2.0](LICENSE)。共享包的来源说明见
[NOTICE](packages/decoder-runtime/src/backline_decoder_runtime/NOTICE)。

AMD、AMD Ryzen、AMD Ryzen Threadripper、AMD Instinct、AMD ROCm、Radeon、Versal 和
Xilinx 是 Advanced Micro Devices, Inc. 的商标。

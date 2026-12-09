# Working in this repository — instructions for AI agents

## Select the affected component

- For EvoDecode integration, start in `packages/decoder-runtime/`. CPU callback and queue changes belong in `direct.py`, local RDMA in `rdma.py` and `rdma.cpp`. The consuming project owns QECFrame conversion, model weights and inference.
- For runtime changes, run the [session, callback and wheel checks](docs/developer.md#构建与验收). Record the exact package version. A wire or lifecycle change also requires an EvoDecode integration check with its matching wheel.

## Safety

* Do not commit, push or amend unless asked. Never commit to `main` directly.

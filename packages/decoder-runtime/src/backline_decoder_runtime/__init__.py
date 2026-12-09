"""Shared Backline decoder runtime (independent of EvoDecode and GPU libraries)."""
from .native_callback import CALLBACK, CompiledBatchCallback, NativeBatchCallback, NativeCallback
from .exchange import build_exchange
from .direct import DirectSession
from .build import build_coprocessor

__version__ = "0.4.0"
__all__ = ["DirectSession", "CALLBACK", "CompiledBatchCallback", "NativeCallback", "NativeBatchCallback", "build_exchange", "build_coprocessor"]

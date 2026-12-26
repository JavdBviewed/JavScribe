"""MOSS 子系统的异常类型。"""
from __future__ import annotations


class JobCancelledError(RuntimeError):
    """任务被取消或服务停止（分块识别/翻译在检查点抛出）。"""

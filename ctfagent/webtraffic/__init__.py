"""Web 流量留痕、索引与凭据整理（P0-2）。

按会话/题目工作区隔离，所有 HTTP 交换落盘并写入本地 SQLite 索引；
凭据正文单独以 0600 文件保存，数据库仅存 ``cred:<label>`` 引用。
"""

from .store import TrafficStore, url_template

__all__ = ["TrafficStore", "url_template"]

"""
当前唯一允许的资源交付格式。扩展不能自行选择文件格式或绕开内容核验。
"""

from pathlib import Path
from urllib.parse import urlsplit

# 有界读取，拒绝异常大小或截断的播放地址。
MAX_BYTES = 8192


def accepts(path: Path) -> bool:
    """
    检查交付和整理目标所用的文件类型，目录及文件系统安全由交付流程另行检查。

    :param path: 已提交的文件名或本地路径
    :return: 是否使用允许的后缀
    """
    return path.suffix.lower() == ".strm"


def validate(data: bytes) -> None:
    """
    只允许单行 UTF-8 播放地址，不发起网络请求。

    :param data: 从已核实文件读取的完整内容
    :raises ValueError: 数据不符合 STRM 格式约束
    """
    url = data.decode("utf-8").removesuffix("\n").removesuffix("\r")
    parsed = urlsplit(url)
    if (
        not url.isprintable() or any(char.isspace() for char in url) or "\\" in url
        or parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
        or parsed.fragment or parsed.port == 0
    ):
        raise ValueError("STRM 必须是单行播放地址")

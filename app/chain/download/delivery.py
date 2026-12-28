"""
将获取方交付的单部电影 STRM 交给本地整理链，并核实落盘文件和历史归属。
"""

import os
import re
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from app.application.history import (
    DownloadFileWrite,
    DownloadHistoryRepository,
    DownloadHistoryWrite,
    TransferHistoryRepository,
    TransferHistorySnapshot,
    get_download_owner,
)
from app.chain.media import MediaChain
from app.chain.transfer.facade import TransferChain
from app.domain.context import MediaInfo
from app.domain.meta.metabase import MetaBase
from app.domain.resources import AcquisitionRequest, AcquisitionResult, AcquisitionStatus, Resource
from app.schemas.file import FileItem
from app.schemas.system import TransferDirectoryConf
from app.schemas.types import MediaSource, MediaType

_MAX_STRM_BYTES = 8192


def _directory(path: Path) -> bool:
    """
    只允许真实、已存在且不含符号链接的本地绝对目录。
    """
    return (
        path.is_absolute() and path != path.parent and path.is_dir()
        and path.resolve(strict=True) == path and os.access(path, os.W_OK | os.X_OK)
    )


def _read_strm(path: Path) -> bytes:
    """
    有界读取无其他硬链接的普通文件。核实实际打开的文件，拒绝在检查后被替换的路径。
    """
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= _MAX_STRM_BYTES:
        raise ValueError("STRM 文件不符合交付条件")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened) or opened.st_nlink != 1:
            raise ValueError("STRM 文件已变更")
        content = stream.read(_MAX_STRM_BYTES + 1)
    if len(content) != before.st_size:
        raise ValueError("STRM 文件长度已变更")
    return content


def _staged(source: Path) -> bytes:
    """
    本阶段只接收私有目录顶层的一个 STRM，禁止额外交付会被整理链一并处理的附件。
    """
    folder = source.parent
    if not _directory(folder) or list(folder.iterdir()) != [source]:
        raise ValueError("暂存目录不符合交付条件")
    info = folder.stat()
    if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise ValueError("暂存目录不属于当前进程或权限过宽")
    data = _read_strm(source)
    url = data.decode("utf-8").removesuffix("\n").removesuffix("\r")
    parsed = urlsplit(url)
    if (
        not url.isprintable() or any(char.isspace() for char in url) or "\\" in url
        or parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
        or parsed.fragment or parsed.port == 0
    ):
        raise ValueError("STRM 必须是单行播放地址")
    return data


def _check_target(library: Path, target: Path) -> None:
    """
    同时保护刮削会写入的目录。即使悬空链接也不能被当作可新建的目标。
    """
    if (
        not _directory(library) or not target.is_relative_to(library) or target == library
        or target.suffix.lower() != ".strm" or not target.as_posix().isprintable()
        or ".." in target.parts or target.resolve() != target
    ):
        raise ValueError("整理目标越出媒体库或路径无效")
    if target.parent.exists():
        for entry in target.parent.iterdir():
            info = entry.lstat()
            if stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
                raise ValueError("整理目标目录包含不安全的链接")


def _movie(resource: Resource) -> MediaInfo:
    """
    只认宿主按电影编号重新识别的完整资料，禁止借用搜索结果中的展示标题指定文件名。
    """
    if (
        resource.media_type != MediaType.MOVIE.value or resource.media_source != MediaSource.TMDB.value
        or not re.fullmatch(r"[1-9][0-9]{0,8}", resource.media_id or "")
        or resource.season is not None or resource.episodes
    ):
        raise ValueError("本次交付只支持 TMDb 单部电影")
    movie = MediaChain().recognize_media(
        mtype=MediaType.MOVIE, media_source=MediaSource.TMDB, media_id=resource.media_id,
    )
    if (
        not movie or not movie.title or movie.type != MediaType.MOVIE
        or movie.media_source != MediaSource.TMDB or movie.media_id != resource.media_id
    ):
        raise ValueError("无法核实电影身份")
    return movie


@dataclass(frozen=True, slots=True)
class _Delivery:
    """
    同一次预览、整理、历史核验和重试共用的只读输入。

    :param source: 已确认在本次私有目录顶层的暂存文件
    :param library: 获取方配置的本地媒体库
    :param movie: 宿主核实的电影资料
    :param download_hash: 独立于种子哈希的资源交付键
    :param owner: 服务器认证的发起账号身份
    :param content: 首次检查的原始字节，可能包含播放凭据，不得输出
    :param is_current: 当前注册实例及暂存目录是否仍属于本请求
    """

    source: Path
    library: Path
    movie: MediaInfo
    download_hash: str
    owner: str
    content: bytes = field(repr=False)
    is_current: Callable[[], bool] = field(repr=False)

    def verify(self, target: Optional[Path] = None) -> None:
        """
        在整理和结算边界复查提供方、源文件以及已复制目标，不覆盖已编辑文件。
        """
        if not self.is_current() or _staged(self.source) != self.content:
            raise ValueError("交付来源已变更")
        if target is not None:
            _check_target(self.library, target)
            if _read_strm(target) != self.content:
                raise ValueError("目标文件与交付内容不一致")

    def transfer(self, chain: TransferChain, *, preview: bool) -> str | dict[str, Any]:
        """
        预览与复制共用同一电影资料及目录配置。整理时不传任务哈希，避免触发下载器完成回写。
        """
        self.verify()
        info = self.source.stat()
        item = FileItem(
            storage="local", type="file", path=self.source.as_posix(), name=self.source.name,
            basename=self.source.stem, extension=self.source.suffix[1:], size=info.st_size,
            modify_time=info.st_mtime, modify_time_ns=info.st_mtime_ns, change_time_ns=info.st_ctime_ns,
        )
        directory = TransferDirectoryConf(
            storage="local", download_path=self.source.parent.as_posix(),
            library_storage="local", library_path=self.library.as_posix(), transfer_type="copy",
            overwrite_mode="never", renaming=True, scraping=True, notify=False,
        )
        meta = MetaBase(title=self.source.name, isfile=True)
        meta.type, meta.name, meta.year = MediaType.MOVIE, self.movie.title or "", self.movie.year
        ok, result = chain.do_transfer(
            fileitem=item, mediainfo=self.movie, meta=meta, mtype=MediaType.MOVIE,
            media_source=MediaSource.TMDB, media_id=self.movie.media_id,
            target_directory=directory, target_storage="local", target_path=self.library,
            transfer_type="copy", scrape=True, library_type_folder=False, library_category_folder=False,
            min_filesize=0, manual=True, background=False, force=False, preview=preview,
            continue_callback=self.is_current,
        )
        if not ok:
            raise ValueError("电影整理未完成")
        return result

    def check_history(self, history: Optional[TransferHistorySnapshot], target: Path) -> TransferHistorySnapshot:
        """
        核对实际整理历史，拒绝失败、外部登记和属于其他电影或下载器的记录。
        """
        if (
            not history or not history.status or history.origin == "external"
            or history.type != MediaType.MOVIE.value or history.media_source != MediaSource.TMDB
            or history.media_id != self.movie.media_id or history.dest != target.as_posix()
            or history.dest_storage != "local" or history.src_storage != "local" or history.downloader
        ):
            raise ValueError("整理记录与实际交付不符")
        return history

    def copy(self, chain: TransferChain, histories: TransferHistoryRepository) -> Path:
        """
        仅复制预览中的唯一文件，落盘核实后再关联资源键，供后续结算重试定位。
        """
        preview = self.transfer(chain, preview=True)
        items = preview.get("items") if isinstance(preview, dict) else None
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise ValueError("预览未得到唯一整理目标")
        item = items[0]
        if not item.get("success") or item.get("source") != self.source.as_posix() or not item.get("target"):
            raise ValueError("预览与交付文件不一致")
        target = Path(item["target"])
        _check_target(self.library, target)
        if target.exists():
            raise ValueError("已有文件不能作为本次交付")
        self.transfer(chain, preview=False)
        self.verify(target)
        result = histories.get_success_by_src(self.source.as_posix(), "local")
        record = self.check_history(result, target)
        if record.src != self.source.as_posix() or record.download_hash:
            raise ValueError("整理记录不属于本次复制")
        histories.update_download_hash(record.id, self.download_hash)
        return target

    def deliver(self, chain: TransferChain) -> tuple[Path, bool]:
        """
        同一请求已有整理记录时，只能复核原目标。凭据或下载历史提交失败允许补做结算。
        """
        transfers: TransferHistoryRepository = chain.transfer_history_repository
        downloads: DownloadHistoryRepository = chain.download_history_repository
        prior = downloads.get_by_hash(self.download_hash)
        records = transfers.list_by_hash(self.download_hash)
        if prior and (prior.owner_identity != self.owner or prior.downloader or prior.media_id != self.movie.media_id
                      or prior.media_source != MediaSource.TMDB or prior.type != MediaType.MOVIE.value):
            raise ValueError("下载历史归属或电影不一致")
        if not prior and downloads.get_files_by_hash(self.download_hash):
            raise ValueError("已有文件索引缺少对应下载历史")
        if records:
            if len(records) != 1 or not records[0].dest:
                raise ValueError("无法确认原整理记录")
            target = Path(records[0].dest)
        elif prior:
            raise ValueError("下载历史缺少整理记录")
        else:
            target = self.copy(chain, transfers)
        self.verify(target)
        record = self.check_history(transfers.get_by_dest(target.as_posix(), "local"), target)
        if record.download_hash != self.download_hash:
            raise ValueError("整理记录未关联本次请求")
        if prior:
            files = downloads.get_files_by_hash(self.download_hash, state=1)
            if prior.path != target.as_posix() or len(files) != 1 or files[0].fullpath != prior.path:
                raise ValueError("下载文件索引与最终文件不一致")
        return target, prior is not None

    def save(self, downloads: DownloadHistoryRepository, request: AcquisitionRequest, target: Path) -> None:
        """
        只登记持久存在的库内文件和资源身份。凭据、候选扩展数据与临时路径不写入下载历史。
        """
        resource = request.resource
        history = DownloadHistoryWrite(
            path=target.as_posix(), type=MediaType.MOVIE.value, title=self.movie.title or "",
            year=self.movie.year, media_source=MediaSource.TMDB, media_id=self.movie.media_id,
            image=self.movie.get_backdrop_image(), poster=self.movie.get_poster_image(),
            download_hash=self.download_hash, owner_identity=self.owner, task_reference=request.request_id,
            date=time.strftime("%Y-%m-%d %H:%M:%S"),
            note={"resource": {"type_id": resource.type_id, "source_id": resource.source_id,
                               "resource_id": resource.resource_id}},
        )
        index = DownloadFileWrite(
            download_hash=self.download_hash, fullpath=target.as_posix(),
            savepath=target.parent.as_posix(), filepath=target.name,
        )
        downloads.add(history, (index,))


def deliver_resource(
    request: AcquisitionRequest,
    result: AcquisitionResult,
    *,
    library_root: str,
    is_current: Callable[[], bool],
    commit: Callable[[], None],
) -> bool:
    """
    同步交付一部电影。先验证文件和整理历史，再提交播放凭据，最后原子记录下载与文件索引。

    :param request: 本次经授权的获取请求
    :param result: 已按回执契约重新校验的获取结果
    :param library_root: 获取方已配置的本地媒体库根目录
    :param is_current: 检查获取方与暂存目录是否仍有效
    :param commit: 确认整理后由调度层提交获取方凭据，持久化失败须抛错
    :return: 文件与记录均经核实时返回真
    :raises ValueError: 交付不符合要求或历史不一致，调度层统一脱敏
    """
    owner = get_download_owner()
    if not owner or not request.staging_dir or result.status != AcquisitionStatus.COMPLETED or len(result.files) != 1:
        raise ValueError("缺少有效账号或单文件完成回执")
    name = result.files[0]
    folder, library = Path(request.staging_dir), Path(library_root)
    if (
        not is_current() or Path(name).name != name or Path(name).suffix.lower() != ".strm"
        or not name.isprintable() or not _directory(library)
        or folder.is_relative_to(library) or library.is_relative_to(folder)
    ):
        raise ValueError("交付文件或目标库无效")
    source = folder / name
    data = _staged(source)
    delivery = _Delivery(
        source=source, library=library, movie=_movie(request.resource), download_hash=f"resource:{request.request_id}",
        owner=owner, content=data, is_current=is_current,
    )
    chain = TransferChain()
    target, existing = delivery.deliver(chain)
    commit()
    delivery.verify(target)
    if not existing:
        delivery.save(chain.download_history_repository, request, target)
    return True

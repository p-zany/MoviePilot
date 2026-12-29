"""
电影与单集资源交付、文件保护与历史关联。模拟识别及整理动作，读写真实临时文件和测试数据库。
"""

import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import app.chain.download.delivery as delivery
from app.application.history import TransferHistoryWrite, scoped_download_owner
from app.chain.base import ChainBase
from app.db.models.downloadhistory import DownloadFiles, DownloadHistory
from app.db.models.downloadtask import DownloadTask
from app.db.models.transferhistory import TransferHistory
from app.domain.context import MediaInfo
from app.domain.resources import AcquisitionRequest, AcquisitionResult, AcquisitionStatus, Resource
from app.schemas.types import MediaSource, MediaType

_OWNER = "a" * 32
_PAYLOAD = b"https://play.example.test/media/demo\n"
_KEY = "resource:" + "d" * 64


@pytest.fixture
def job(tmp_path, db, monkeypatch):
    """
    独占测试用例的私有目录和短事务历史，记录调用顺序并允许在各阶段注入错误。
    """
    db.watermark(DownloadTask, DownloadHistory, DownloadFiles, TransferHistory)
    host = ChainBase()
    folder, library = tmp_path / "staging", tmp_path / "library"
    folder.mkdir(mode=0o700)
    library.mkdir()
    source = folder / "demo.strm"
    source.write_bytes(_PAYLOAD)
    movie = MediaInfo(media_source=MediaSource.TMDB, media_id="123", title="镜子", year="1975", type=MediaType.MOVIE)
    resource = Resource(
        type_id="test.video", source_id="test.source", resource_id="demo", title="来源标题",
        media_source=MediaSource.TMDB.value, media_type=MediaType.MOVIE.value, media_id="123",
        attributes={"ignored": "不保存"},
    )
    case = SimpleNamespace(
        folder=folder, library=library, source=source, target=library / "镜子 (1975)" / "镜子 (1975).strm",
        request=AcquisitionRequest(request_id="d" * 64, staging_dir=str(folder), resource=resource),
        result=AcquisitionResult(status=AcquisitionStatus.COMPLETED, files=(source.name,)),
        recognize=Mock(return_value=movie), current=Mock(return_value=True), commit=Mock(),
        downloads=host.download_history_repository, transfers=host.transfer_history_repository,
    )

    def transfer(*, preview, fileitem, **kwargs):
        """
        只模拟整理动作与预览，历史通过真实事务提交，确保归属和关联键确实能够读回。
        """
        assert kwargs["meta"].name == movie.title
        if movie.type == MediaType.MOVIE:
            assert kwargs["mediainfo"] is movie
        else:
            assert kwargs["mediainfo"] is not movie and movie.season is None
            assert kwargs["mediainfo"].season == kwargs["season"] == kwargs["meta"].begin_season
            assert kwargs["meta"].begin_episode == case.request.resource.episodes[0]
        assert kwargs["target_directory"].overwrite_mode == "never"
        assert kwargs["target_storage"] == "local" and kwargs["target_path"] == library
        assert kwargs["transfer_type"] == "copy" and kwargs["scrape"]
        assert kwargs["manual"] and not kwargs["background"] and not kwargs["force"]
        assert kwargs["download_hash"] == _KEY and not kwargs.get("downloader")
        target = case.target
        if preview:
            return True, {"items": [{
                "source": fileitem.path, "target": str(target), "success": True,
                "season": kwargs["season"], "episode": kwargs["meta"].begin_episode,
            }]}
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(Path(fileitem.path).read_bytes())
        case.transfers.replace(TransferHistoryWrite(
            src=fileitem.path, dest=str(target), src_storage="local", dest_storage="local", mode="copy",
            title=movie.title, type=movie.type.value, media_source=MediaSource.TMDB, media_id="123",
            download_hash=kwargs["download_hash"], seasons=kwargs["meta"].season, episodes=kwargs["meta"].episode,
        ))
        return True, ""

    case.transfer = Mock(side_effect=transfer)
    chain = replace(delivery.get_chain_runtime_context(), resource_transfer_command=case.transfer)
    monkeypatch.setattr(delivery, "MediaChain", lambda: SimpleNamespace(recognize_media=case.recognize))
    monkeypatch.setattr(delivery, "get_chain_runtime_context", lambda: chain)
    return case


def _run(case, *, owner=_OWNER):
    """
    像调度器一样传递认证账号、提供方代际和凭据提交回调。
    """
    with scoped_download_owner(owner):
        return delivery.deliver_resource(
            case.request, case.result, library_root=str(case.library), is_current=case.current, commit=case.commit,
        )


def _restage(case):
    """
    模拟上次请求的私有目录被回收，同一资源改用新目录重新交付。
    """
    case.source.unlink()
    case.folder.rmdir()
    case.folder = case.folder.with_name("retry")
    case.folder.mkdir(mode=0o700)
    case.source = case.folder / "demo.strm"
    case.source.write_bytes(_PAYLOAD)
    case.request = case.request.model_copy(update={"staging_dir": str(case.folder)})


def test_delivery_reuses_only_verified_owner_file_and_histories(job):
    """
    复用必须重新核实凭据、账号与文件，不能再次复制、伪造种子或修改用户内容。
    """
    assert _run(job)
    job.recognize.assert_called_once_with(mtype=MediaType.MOVIE, media_source=MediaSource.TMDB, media_id="123")
    assert [call.kwargs["preview"] for call in job.transfer.call_args_list] == [True, False]
    assert job.target.read_bytes() == _PAYLOAD
    prior = job.downloads.get_by_hash(_KEY)
    assert prior.owner_identity == _OWNER and prior.path == str(job.target)
    assert prior.title == "镜子" and prior.media_id == "123"
    assert not prior.downloader and not prior.torrent_name and not prior.torrent_site
    assert prior.note == {"resource": {"source_id": "test.source", "type_id": "test.video", "resource_id": "demo"}}
    assert len(job.transfers.list_by_hash(_KEY)) == 1
    assert job.transfers.get_by_dest(str(job.target), "local").download_hash == _KEY
    _restage(job)
    assert _run(job)
    assert job.downloads.get_by_hash(_KEY).id == prior.id
    index, = job.downloads.get_files_by_hash(_KEY)
    assert index.state == 1 and index.fullpath == prior.path and not index.downloader and not index.torrentname
    assert Path(index.savepath) / index.filepath == job.target
    with pytest.raises(ValueError):
        _run(job, owner="b" * 32)
    job.target.write_bytes(b"user edit")
    with pytest.raises(ValueError):
        _run(job)
    assert job.target.read_bytes() == b"user edit"
    assert job.transfer.call_count == 2 and job.commit.call_count == 2


@pytest.mark.parametrize("failed", ["credentials", "database"])
def test_retry_finishes_only_missing_settlement(job, failed, monkeypatch):
    """
    整理成功但凭据或数据库提交失败时不报告成功，重试只补齐结算。
    """
    with monkeypatch.context() as patch:
        if failed == "credentials":
            patch.setattr(job, "commit", Mock(side_effect=RuntimeError))
        else:
            patch.setattr(job.downloads, "add", Mock(side_effect=RuntimeError))
        with pytest.raises(RuntimeError):
            _run(job)
    assert job.downloads.get_by_hash(_KEY) is None
    assert job.downloads.get_files_by_hash(_KEY) == []
    assert len(job.transfers.list_by_hash(_KEY)) == 1
    inode = job.target.stat().st_ino
    _restage(job)
    assert _run(job)
    assert job.target.stat().st_ino == inode and job.transfer.call_count == 2
    assert job.downloads.get_by_hash(_KEY).owner_identity == _OWNER
    assert len(job.downloads.get_files_by_hash(_KEY)) == 1


@pytest.mark.parametrize("problem", [
    "accepted", "extra", "folder_link", "symlink", "hardlink", "fifo", "outside", "multiline",
    "empty", "large", "not_url", "not_file", "not_private", "not_movie", "wrong_movie", "reload",
])
def test_invalid_handoff_never_reaches_transfer(job, problem):
    """
    不信任回执、暂存内容或搜索标题，必须在本地整理前拒绝危险输入。
    """
    if problem == "accepted":
        job.result = AcquisitionResult(status=AcquisitionStatus.ACCEPTED, task_id="task")
    elif problem == "extra":
        (job.folder / "notes.nfo").write_bytes(b"extra")
    elif problem == "folder_link":
        linked = job.folder.with_name("linked")
        linked.symlink_to(job.folder, target_is_directory=True)
        job.request = job.request.model_copy(update={"staging_dir": str(linked)})
    elif problem in {"symlink", "hardlink", "fifo", "not_file"}:
        original = job.source.rename(job.library / "original.strm")
        if problem == "symlink":
            job.source.symlink_to(original)
        elif problem == "hardlink":
            job.source.hardlink_to(original)
        elif problem == "fifo":
            os.mkfifo(job.source)
        else:
            job.source.mkdir()
    elif problem == "outside":
        job.result = job.result.model_copy(update={"files": ("../demo.strm",)})
    elif problem == "not_private":
        job.folder.chmod(0o755)
    elif problem == "not_movie":
        resource = job.request.resource.model_copy(update={"media_type": MediaType.TV.value})
        job.request = job.request.model_copy(update={"resource": resource})
    elif problem == "wrong_movie":
        job.recognize.return_value.media_id = "999"
    elif problem == "reload":
        job.current.return_value = False
    else:
        job.source.write_bytes({
            "multiline": _PAYLOAD * 2, "empty": b"", "large": _PAYLOAD * 300, "not_url": b"file:///tmp/file",
        }[problem])
    with pytest.raises(ValueError):
        _run(job)
    job.transfer.assert_not_called()
    job.commit.assert_not_called()


@pytest.mark.parametrize("problem", ["escape", "existing", "link", "sidecar", "source_changed", "reload"])
def test_preview_cannot_replace_existing_files_or_escape_library(job, problem):
    """
    即使与交付内容相符，没有对应历史的原文件也不能冒领。预览后的文件和代际需复核。
    """
    job.target.parent.mkdir()
    if problem == "escape":
        job.target = job.library.parent / "outside.strm"
    elif problem == "existing":
        job.target.write_bytes(_PAYLOAD)
    elif problem == "link":
        job.target.symlink_to(job.library / "unpublished.strm")
    elif problem == "sidecar":
        job.target.with_suffix(".nfo").symlink_to(job.library.parent / "other.nfo")
    else:
        transfer = job.transfer.side_effect

        def interrupted(**kwargs):
            """
            在预览返回时模拟来源重载或暂存文件被篡改。
            """
            result = transfer(**kwargs)
            if problem == "source_changed":
                job.source.write_bytes(b"https://example.test/changed\n")
            else:
                job.current.return_value = False
            return result

        job.transfer.side_effect = interrupted
    with pytest.raises(ValueError):
        _run(job)
    assert job.transfer.call_count == 1 and job.transfer.call_args.kwargs["preview"]
    job.commit.assert_not_called()
    if problem == "existing":
        assert job.target.read_bytes() == _PAYLOAD
    else:
        assert not job.target.exists()


@pytest.mark.parametrize("missing", ["index", "history", "file"])
def test_retry_requires_complete_success_evidence(job, missing, monkeypatch):
    """
    不恢复已删除文件，也不把丢失或失效的历史、文件索引当作成功。
    """
    assert _run(job)
    _restage(job)
    if missing == "index":
        monkeypatch.setattr(job.downloads, "get_files_by_hash", Mock(return_value=[]))
    elif missing == "history":
        job.transfers.delete(job.transfers.list_by_hash(_KEY)[0].id)
    else:
        job.target.unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        _run(job)
    assert job.transfer.call_count == 2 and job.commit.call_count == 1
    assert job.target.exists() == (missing != "file")


@pytest.fixture
def episode_job(job, monkeypatch):
    """
    使用特别篇覆盖零季号，并保留宿主识别返回的原媒体对象以检查跨请求污染。
    """
    job.target = job.library / "镜子 (1975)" / "Season 00" / "镜子 (1975) - S00E02.strm"
    job.recognize.return_value.type = MediaType.TV
    resource = job.request.resource.model_copy(update={"media_type": MediaType.TV.value, "season": 0, "episodes": (2,)})
    job.request = job.request.model_copy(update={"resource": resource})
    job.tmdb = Mock(return_value=[SimpleNamespace(season_number=0, episode_number=2)])
    monkeypatch.setattr(delivery, "TmdbChain", lambda: SimpleNamespace(tmdb_episodes=job.tmdb))
    return job


def test_episode_delivery_records_only_verified_season_and_episode(episode_job):
    """
    下载和整理历史登记相同的单集，重试仍需核实季集和目标，但不重复复制。
    """
    job = episode_job
    assert _run(job)
    job.tmdb.assert_called_once_with(tmdbid=123, season=0)
    job.commit.assert_called_once_with(job.target)
    download = job.downloads.get_by_hash(_KEY)
    record, = job.transfers.list_by_hash(_KEY)
    assert (download.type, download.seasons, download.episodes) == (MediaType.TV.value, "S00", "E02")
    assert (record.type, record.seasons, record.episodes) == (MediaType.TV.value, "S00", "E02")
    assert download.path == record.dest == str(job.target)
    _restage(job)
    assert _run(job)
    assert job.transfer.call_count == 2 and job.commit.call_count == 2
    job.tmdb.return_value = []
    with pytest.raises(ValueError):
        _run(job)
    assert job.commit.call_count == 2


@pytest.mark.parametrize("problem", ["wrong_season", "ambiguous", "group", "template", "link", "other_version"])
def test_episode_never_overwrites_library_or_accepts_other_numbering(episode_job, problem):
    """
    仅允许明确的 TMDb 原始季集；拒绝不安全的剧目录和覆盖同集的多集文件。
    """
    job = episode_job
    job.target.parent.mkdir(parents=True)
    if problem == "wrong_season":
        job.tmdb.return_value[0].season_number = 1
    elif problem == "ambiguous":
        job.tmdb.return_value *= 2
    elif problem == "group":
        job.recognize.return_value.episode_group = "other"
    elif problem == "template":
        job.target = job.target.with_name("镜子 (1975) - S00E03.strm")
    elif problem == "link":
        (job.target.parent.parent / "tvshow.nfo").symlink_to(job.library.parent / "external")
    else:
        (job.target.parent / "镜子 S00E01-E03.mkv").write_bytes(b"original")
    with pytest.raises(ValueError):
        _run(job)
    assert not job.target.exists() and not job.downloads.get_by_hash(_KEY)
    assert not job.transfers.list_by_hash(_KEY)
    job.commit.assert_not_called()

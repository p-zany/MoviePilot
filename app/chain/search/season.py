"""
供资源来源使用的分季资料。仅接受原始媒体身份，隔离宿主业务链及供应商数据结构。
"""

import re

from app.domain.resources import ResourceEpisode, ResourceSeason
from app.schemas.types import MediaSource, MediaType


def _year(value: object) -> int | None:
    """
    只投影四位公历年份。
    """
    text = str(value)
    return int(text) if re.fullmatch("[12][0-9]{3}", text) else None


def _episodes(media_id: str, season: int) -> tuple[ResourceEpisode, ...]:
    """
    读取原始分季，拒绝混季、重复或非法集号，不用数组位置猜集号。
    """
    from app.chain.tmdb import TmdbChain

    entries: dict[int, ResourceEpisode] = {}
    for item in TmdbChain().tmdb_episodes(tmdbid=int(media_id), season=season):
        number = item.episode_number
        if (type(item.season_number) is not int or item.season_number != season
                or type(number) is not int or not 1 <= number <= 9999 or number in entries):
            raise ValueError("剧季分集编号不一致")
        entries[number] = ResourceEpisode(
            number=number, title=item.name or f"第 {number} 集", air_date=item.air_date or "", runtime=item.runtime or 0,
        )
    if not entries:
        raise ValueError("未获取到该季的分集资料")
    return tuple(entries[number] for number in sorted(entries))


def load_resource_season(media_source: str, media_id: str, season: int) -> ResourceSeason:
    """
    从宿主媒体识别与分季元数据中取得用于资源匹配的资料。同步调用，来源应在工作线程中使用。

    :param media_source: 标准媒体资料来源，目前仅接受 TMDb
    :param media_id: 剧集原生编号
    :param season: 非负季号，零表示特别篇
    :return: 已核实媒体身份和分季的不可变资料
    :raises ValueError: 目标无效、识别结果不一致、使用其他剧集组或分集资料无效
    """
    if (media_source != MediaSource.TMDB or not isinstance(media_id, str)
            or not re.fullmatch("[1-9][0-9]{0,8}", media_id) or type(season) is not int or not 0 <= season <= 999):
        raise ValueError("剧集来源、编号或季号无效")
    from app.chain.media import MediaChain

    show = MediaChain().recognize_media(mtype=MediaType.TV, media_source=MediaSource.TMDB, media_id=media_id)
    if not (show and show.type == MediaType.TV and show.media_source == MediaSource.TMDB
            and show.media_id == media_id and show.title and not show.episode_group):
        raise ValueError("无法识别目标剧集或采用了其他剧集组")
    aliases = tuple(dict.fromkeys(
        name for name in (show.original_title, show.en_title, *(show.names or []))
        if isinstance(name, str) and name and name != show.title
    ))
    actors = getattr(show, "actors", None)
    lead = actors[0] if actors else ""
    if isinstance(lead, dict):
        lead = lead.get("name", "")
    return ResourceSeason(
        title=show.title, aliases=aliases, episodes=_episodes(media_id, season),
        year=_year(getattr(show, "year", None)), lead=lead if isinstance(lead, str) else "",
        season_year=_year((getattr(show, "season_years", None) or {}).get(season)),
    )

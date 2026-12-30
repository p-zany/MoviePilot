"""
在宿主订阅及默认规则的写入边界核对来源权限。来源能力始终由当前注册表提供。
"""

from dataclasses import replace
from typing import Any

from fastapi import HTTPException, Request, Security

from app.adapters.web.security.access import oauth2_scheme_manual_error
from app.api.principal import ApiPrincipal
from app.application.configuration import get_configured_system_config
from app.application.subscription.contract import SubscriptionSnapshot
from app.chain.search.resources import validate_subscription_sources
from app.chain.subscribe.facade import SubscribeChain
from app.chain.subscribe.policy import supports_online_target
from app.chain.subscribe.resources import bound_group, source_order
from app.domain.resources import BUILTIN_BT_SOURCE_ID, validate_source_keys
from app.schemas.subscribe import Subscribe, SubscriptionResourceScope
from app.schemas.types import MediaSource, MediaType, SystemConfigKey


async def get_subscription_bearer(
    request: Request, bearer: str | None = Security(oauth2_scheme_manual_error),
) -> str | None:
    """
    复用用户认证依赖读取的 Bearer，固定凭据和代办请求不授予额外来源权限。

    :param request: 当前请求，宿主标记为 Agent 代办时只收窄权限
    :param bearer: 用户认证使用的同一份令牌，不替代账号及签名校验
    :return: 登录令牌或空值
    """
    if any(key.lower().startswith("x-moviepilot-agent-") for key in request.headers):
        return None
    return bearer


def can_select_sources(user: ApiPrincipal, bearer: str | None) -> bool:
    """
    只允许已通过网页登录认证的本地管理员为本人的订阅授权扩展来源。

    :param user: 已通过激活状态核验的账号
    :param bearer: 与用户认证使用同一依赖的登录令牌，固定 API 凭据不携带
    :return: 是否可授权扩展来源
    """
    return bool(
        bearer and user.is_superuser and getattr(user, "account_type", None) == "local"
        and getattr(user, "notification_identity", None) and not getattr(user, "authorization_id", None)
    )


def _owns_subscription(user: ApiPrincipal, record: SubscriptionSnapshot) -> bool:
    """
    使用不可变账号身份核验归属，避免管理员代其他人指定来源。
    """
    return bool(
        record.owner_identity and record.owner_identity == user.notification_identity and record.username == user.name
    )


def project_resource_scope(user: ApiPrincipal, record: SubscriptionSnapshot, view: Subscribe) -> None:
    """
    为本人的影视订阅详情填充实际顺序及绑定摘要，内部范围标识不进入响应。

    :param user: 当前网页管理员
    :param record: 已读取的订阅快照
    :param view: 待补充的公开视图
    """
    if record.type not in (MediaType.MOVIE.value, MediaType.TV.value) or not _owns_subscription(user, record):
        return
    try:
        group = bound_group(record)
        view.resource_sources = source_order(record, group)
    except ValueError as error:
        raise HTTPException(status_code=409, detail="订阅范围已变化，请重新核对分组") from error
    if group:
        view.resource_scope = SubscriptionResourceScope(source_key=group.source_key, title=group.title)


def check_created_sources(
    options: dict[str, Any], media_type: MediaType | None, user: ApiPrincipal, bearer: str | None,
) -> None:
    """
    校验显式选择。网页管理员省略时由创建链按最终识别结果固化默认顺序，其他账号只用站点。

    :param options: 已裁剪的订阅写入选项
    :param media_type: 请求中的媒体类型
    :param user: 当前账号
    :param bearer: 登录认证令牌
    """
    sources = options.get("resource_sources")
    if media_type == MediaType.MUSIC:
        if sources is not None:
            raise ValueError("音乐订阅不支持选择影视来源")
        return
    if not can_select_sources(user, bearer):
        if sources is not None and sources != [BUILTIN_BT_SOURCE_ID]:
            raise HTTPException(status_code=403, detail="请使用本地管理员账号登录后选择来源")
        options["resource_sources"] = [BUILTIN_BT_SOURCE_ID]
        return
    if sources is not None and sources != [BUILTIN_BT_SOURCE_ID]:
        if media_type not in (MediaType.MOVIE, MediaType.TV):
            raise ValueError("选择订阅来源时请指定电影或电视剧")
        validate_subscription_sources(SubscribeChain().pluginmanager.resource_registry, media_type.value, sources)


def _check_target(
    sources: list[str], options: dict[str, Any], record: SubscriptionSnapshot | None = None,
) -> None:
    """
    默认规则按 TMDb 的普通编排校验。混合来源保留优先级，执行时由宿主按能力跳过。
    """
    if BUILTIN_BT_SOURCE_ID in sources:
        return
    target = record or SubscriptionSnapshot(id=0, name="", media_source=MediaSource.TMDB)
    fields = ("best_version", "episode_group", "media_category_id", "media_category")
    if record is not None:
        target = replace(target, media_source=options.get("media_source", record.media_source))
    target = replace(target, **{key: options[key] for key in fields if key in options})
    if not supports_online_target(target):
        raise ValueError("当前目标无法使用在线来源，请选择 PT 站点或调整订阅规则")


def check_updated_sources(
    options: dict[str, Any], record: SubscriptionSnapshot, user: ApiPrincipal, bearer: str | None,
) -> None:
    """
    普通编辑只改变顺序和选源，不能撤销绑定或让指定范围迁移到其他剧季。

    :param options: 当前请求明确提交的订阅字段
    :param record: 订阅原始快照
    :param user: 当前账号
    :param bearer: 登录认证令牌
    """
    sources = options.get("resource_sources")
    changed = any(
        key in options and options[key] != getattr(record, key)
        for key in ("type", "media_source", "media_id", "season")
    )
    affects_target = changed or any(
        key in options and options[key] != getattr(record, key)
        for key in ("best_version", "episode_group", "media_category_id", "media_category")
    )
    if sources is None and not affects_target:
        return
    try:
        group = bound_group(record)
    except ValueError as error:
        raise ValueError("请重新核对已绑定的订阅范围") from error
    if changed and group:
        raise ValueError("请先解除已指定的来源，再修改作品或季号")
    existing = source_order(record, group)
    if affects_target or (sources and sources != existing):
        _check_target(sources or existing, options, record)
    if sources is None:
        return
    if sources == existing:
        options.pop("resource_sources")
        return
    if not can_select_sources(user, bearer) or not _owns_subscription(user, record):
        raise HTTPException(status_code=403, detail="仅可为本地管理员本人的订阅修改来源")
    media_type = options.get("type", record.type)
    if media_type not in (MediaType.MOVIE.value, MediaType.TV.value):
        raise ValueError("音乐订阅不支持选择影视来源")
    validate_subscription_sources(
        SubscribeChain().pluginmanager.resource_registry, media_type, sources,
        bound_key=group.source_key if group else None, existing=existing,
    )


def check_default_sources(
    key: str, value: object, user: ApiPrincipal, bearer: str | None,
) -> None:
    """
    在新旧设置入口使用相同的来源能力，旧表单未提交顺序时保留原值。

    :param key: 已解析别名的系统配置键
    :param value: 默认规则或待合并的部分字段
    :param user: 当前管理员
    :param bearer: 登录认证令牌
    """
    media_type = {
        SystemConfigKey.DefaultTvSubscribeConfig.value: MediaType.TV,
        SystemConfigKey.DefaultMovieSubscribeConfig.value: MediaType.MOVIE,
        SystemConfigKey.DefaultMusicSubscribeConfig.value: MediaType.MUSIC,
    }.get(key)
    if not media_type or not isinstance(value, dict):
        return
    value.pop("resource_scope", None)
    value.pop("resource_binding", None)
    if media_type == MediaType.MUSIC:
        if value.get("resource_sources") is not None:
            raise ValueError("音乐订阅不支持选择影视来源")
        return
    previous = get_configured_system_config().get(key)
    existing = previous.get("resource_sources") if isinstance(previous, dict) else None
    if "resource_sources" not in value and existing:
        value["resource_sources"] = existing
    if value.get("resource_sources") is None:
        return
    sources = validate_source_keys(value["resource_sources"])
    _check_target(sources, value)
    if sources == existing or sources == [BUILTIN_BT_SOURCE_ID]:
        return
    if not can_select_sources(user, bearer):
        raise HTTPException(status_code=403, detail="请使用本地管理员账号登录后选择来源")
    validate_subscription_sources(
        SubscribeChain().pluginmanager.resource_registry, media_type.value, sources, existing=existing,
    )

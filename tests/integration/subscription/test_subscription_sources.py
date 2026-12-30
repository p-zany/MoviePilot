"""
订阅来源顺序在设置、创建、编辑、读取和升级中的授权边界。
"""

import importlib
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.dependencies import sources as access
from app.api.endpoints import settings, subscribe
from app.application.subscription.contract import SubscriptionSnapshot, SubscriptionSourceConflictError
from app.application.subscription.mutation import SubscriptionActor, SubscriptionMutationService
from app.application.subscription.query import SubscriptionQueryService
from app.chain.subscribe.create import _source_target_error
from app.chain.subscribe.facade import SubscribeChain
from app.chain.subscribe.resources import subscription_refresh_intervals
from app.db.adapters.outbox import SqlAlchemyAsyncOutboxDispatchStore, SqlAlchemyAsyncOutboxStager
from app.db.adapters.subscription import SessionSubscriptionRepository
from app.db.models.subscribe import Subscribe as SubscriptionRow
from app.db.session import async_session_scope
from app.db.uow import SqlAlchemyAsyncUnitOfWork
from app.domain.resources import BUILTIN_BT_SOURCE_ID, ResourceCapabilities, ResourceType
from app.runtime.extensions.plugin.resources import ResourceRegistry
from app.schemas.subscribe import Subscribe
from app.schemas.system import SystemSettingsUpdateRequest
from app.schemas.token import TokenPayload
from app.schemas.types import MediaSource, MediaType, SystemConfigKey

BT = BUILTIN_BT_SOURCE_ID
VIDEO = "Demo/video"
TV = MediaType.TV.value
KEY = SystemConfigKey.DefaultTvSubscribeConfig.value


def _admin(identity: str = "owner") -> SimpleNamespace:
    """
    当前账号及只读身份用于核验订阅归属。
    """
    return SimpleNamespace(
        id=11, name="alice", account_type="local", is_superuser=True, notification_identity=identity,
    )


@pytest.fixture
def sources(monkeypatch):
    """
    在真实注册表区分普通订阅、指定分组和手动来源，不发起搜索。
    """
    registry = ResourceRegistry()
    video = ResourceType(type_id="demo.video", name="剧集", subscription_media_types=(TV,))
    default = {"type_ids": (video.type_id,), "search": AsyncMock()}
    registry.replace("Demo", ResourceCapabilities(
        types=(video,),
        sources=(
            SimpleNamespace(source_id="video", search_subscription=AsyncMock(), **default),
            SimpleNamespace(source_id="groups", search_group_subscription=AsyncMock(), **default),
            SimpleNamespace(source_id="manual", **default),
        ),
        providers=(SimpleNamespace(
            provider_id="delivery", type_ids=(video.type_id,), library_root="/tv",
            acquire=AsyncMock(), finalize=AsyncMock(),
        ),),
    ))
    chain = SimpleNamespace(
        pluginmanager=SimpleNamespace(resource_registry=registry), async_add=AsyncMock(return_value=(1, "")),
    )
    monkeypatch.setattr(access, "SubscribeChain", lambda: chain)
    monkeypatch.setattr(subscribe, "SubscribeChain", lambda: chain)
    return chain


@pytest.mark.parametrize("keys", [[], "", "builtin.bt", [BT, BT], [0], ["manual"], ["Demo/../test"]])
def test_source_schema_refuses_ambiguous_input(keys):
    """
    无效来源不会被转成缺省值或去重后接受。
    """
    with pytest.raises(ValidationError):
        Subscribe.model_validate({"resource_sources": keys})


def test_public_write_omits_internal_binding_and_preserves_null_order():
    """
    详情回传和伪造内部字段均不能产生分组授权，空值按未提交处理。
    """
    payload = Subscribe.model_validate({
        "resource_sources": None, "resource_scope": {"source_key": VIDEO, "title": "伪造"},
        "resource_binding": {"group": "伪造"},
    }).to_public_write_payload(exclude_unset=True)
    assert not {"resource_binding", "resource_sources", "resource_scope"} & payload.keys()


def test_personal_login_required_for_source_routes(sources):
    """
    真实路由共用网页身份依赖。固定凭据、外部管理员和代办请求不能借用管理员身份授权。
    """
    app = FastAPI()
    app.include_router(subscribe.router, prefix="/subscribe")
    user = _admin()
    token = TokenPayload(sub=user.id, purpose="authentication", super_user=True)
    app.dependency_overrides[subscribe.get_current_active_user_async] = lambda: user
    app.dependency_overrides[subscribe.verify_token] = lambda: token
    headers = {"Authorization": "Bearer fixture"}
    path = "/subscribe/resource/sources"
    body = {"type": TV, "resource_sources": [VIDEO]}
    with TestClient(app) as client:
        assert client.get(path, params={"media_type": TV}).status_code == 403
        assert client.post("/subscribe/", headers={"X-API-KEY": "fixture"}, json=body).status_code == 403
        user.account_type = "external"
        assert client.get(path, params={"media_type": TV}, headers=headers).status_code == 403
        assert client.post("/subscribe/", headers=headers, json=body).status_code == 403
        user.account_type = "local"
        token.agent_channel = "channel"
        assert client.get(path, params={"media_type": TV}, headers=headers).status_code == 403
        agent = {**headers, "X-MoviePilot-Agent-Channel": "channel"}
        assert client.post("/subscribe/", headers=agent, json=body).status_code == 403
        token.agent_channel = None
        sources.async_add.assert_not_awaited()
        response = client.get(path, params={"media_type": TV}, headers=headers)
        assert response.status_code == 200 and response.headers["X-Result-Count"] == "3"
        page = client.get(path, params={"media_type": TV, "page": 2, "count": 1}, headers=headers)
        assert page.headers["X-Total-Count"] == "3" and page.headers["X-Result-Count"] == "1"
        assert page.json()["data"][0]["id"] == VIDEO
        assert client.post("/subscribe/", headers=headers, json=body).json()["success"]
        assert sources.async_add.await_args.kwargs["resource_sources"] == [VIDEO]


@pytest.mark.asyncio
async def test_options_and_authorization_use_live_registry(sources):
    """
    手动来源不出现在订阅选项，指定分组来源不能通过普通创建绕过绑定校验。
    """
    options = await subscribe.subscription_sources(TV, _admin())
    assert [(option.id, option.can_search, option.can_bind) for option in options] == [
        (BT, True, False), (VIDEO, True, False), ("Demo/groups", False, True),
    ]
    assert [item.id for item in await subscribe.subscription_sources("电影", _admin())] == [BT]
    for key in ("Demo/manual", "Demo/groups", "Fake/video"):
        result = await subscribe.create_subscribe(
            subscribe_in=Subscribe(type=TV, resource_sources=[key]), current_user=_admin(), bearer="web",
        )
        assert not result.success
    sources.async_add.assert_not_awaited()
    result = await subscribe.create_subscribe(
        subscribe_in=Subscribe(type=TV, resource_sources=[VIDEO, BT]), current_user=_admin(), bearer="web",
    )
    assert result.success
    assert sources.async_add.await_args.kwargs["resource_sources"] == [VIDEO, BT]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["fixed", "ordinary", "channel", "external"])
async def test_other_actors_cannot_grant_or_inherit_extensions(sources, kind):
    """
    非本人网页管理员的显式授权被拒绝，省略选项时只允许内置站点。
    """
    user = _admin()
    user.is_superuser = kind != "ordinary"
    user.authorization_id = "channel" if kind == "channel" else None
    user.account_type = "external" if kind == "external" else "local"
    bearer = None if kind == "fixed" else "web"
    with pytest.raises(HTTPException) as error:
        await subscribe.create_subscribe(
            subscribe_in=Subscribe(type=TV, resource_sources=[VIDEO]), current_user=user, bearer=bearer,
        )
    assert error.value.status_code == 403
    await subscribe.create_subscribe(subscribe_in=Subscribe(type=TV), current_user=user, bearer=bearer)
    assert sources.async_add.await_args.kwargs["resource_sources"] == [BT]


@pytest.mark.asyncio
async def test_default_settings_are_checked_in_both_routes(monkeypatch, sources):
    """
    新旧设置入口拒绝伪造来源，旧表单更新保留原顺序，默认只选在线时不允许洗版。
    """
    old = {KEY: {"resource_sources": [VIDEO, BT]}}
    monkeypatch.setattr(access, "get_configured_system_config", lambda: old)
    update = AsyncMock(return_value=SimpleNamespace(success=True, message=""))
    runtime = SimpleNamespace(system=SimpleNamespace(update_setting=update))
    for keys in ([], ["Demo/groups"], ["Fake/forged"]):
        value = {"resource_sources": keys}
        assert not (await settings.set_setting(KEY, value, _admin(), runtime, bearer="web")).success
        result = await settings.update_settings(
            SystemSettingsUpdateRequest(setting_key=KEY, value=value), _admin(), runtime, bearer="web",
        )
        assert not result.success
    assert not (await settings.set_setting(
        KEY, {"resource_sources": [VIDEO], "best_version": 1}, _admin(), runtime, bearer="web",
    )).success
    update.assert_not_awaited()
    assert (await settings.set_setting(KEY, {"quality": "4K"}, _admin(), runtime, bearer="web")).success
    assert update.await_args.args[1]["resource_sources"] == [VIDEO, BT]
    assert (await settings.set_setting(KEY, {"resource_sources": [VIDEO]}, _admin(), runtime, bearer="web")).success
    assert sources.pluginmanager.resource_registry.source_snapshot()


def test_default_order_is_frozen_per_creation_and_compatible_with_target(monkeypatch):
    """
    电视剧和电影各用自己的默认顺序，音乐不参与，目标无法执行时不补选未授权站点。
    """
    configured = {KEY: {"resource_sources": [VIDEO, BT]}}
    monkeypatch.setattr("app.chain.subscribe.query.get_configured_system_config", lambda: configured)
    chain = object.__new__(SubscribeChain)
    defaults = chain._SubscribeChain__get_default_kwargs
    selected = defaults(MediaType.TV)
    configured[KEY]["resource_sources"].reverse()
    assert selected["resource_sources"] == [VIDEO, BT]
    assert defaults(MediaType.TV)["resource_sources"] == [BT, VIDEO]
    assert defaults(MediaType.TV, resource_sources=[VIDEO])["resource_sources"] == [VIDEO]
    assert defaults(MediaType.MOVIE)["resource_sources"] == [BT]
    assert "resource_sources" not in defaults(MediaType.MUSIC)
    context = SimpleNamespace(
        title="剧集", episode_group=None, media_source=MediaSource.Douban, options={"resource_sources": [VIDEO]},
    )
    assert _source_target_error(context)
    assert context.options["resource_sources"] == [VIDEO]
    context.options["resource_sources"].append(BT)
    assert _source_target_error(context) is None


def test_refresh_intervals_respect_owner_order_and_bound_scope(sources):
    """
    只向本人已选、可查询的来源读取周期，绑定标识不传给其他来源。单个异常不影响后续来源。
    """
    user = _admin()
    user.is_active = True
    sources.user_repository = SimpleNamespace(get_auth_by_name=lambda **_params: SimpleNamespace(user=user))
    registry = sources.pluginmanager.resource_registry
    video, groups, manual = (registry.get_source(key) for key in ("video", "groups", "manual"))
    video.subscription_refresh_minutes = Mock(return_value=120)
    groups.subscription_refresh_minutes = Mock(return_value=30)
    manual.subscription_refresh_minutes = Mock(return_value=15)
    item = SubscriptionSnapshot(
        id=17, name="剧集", type=TV, state="R", username="alice", owner_identity="owner",
        media_source=MediaSource.TMDB, media_id="102", season=1, activity_key="key",
        resource_sources=[BT, "Demo/groups", "Demo/manual", VIDEO],
        resource_binding={
            "activity_key": "key",
            "target": {
                "subscription_id": 17, "owner_identity": "owner", "media_source": MediaSource.TMDB,
                "media_id": "102", "media_type": TV, "season": 1,
            },
            "group": {
                "plugin_id": "Demo", "source_id": "groups", "type_id": "demo.video",
                "title": "分组", "scope_id": "opaque",
            },
        },
    )
    assert list(subscription_refresh_intervals(sources, item).items()) == [("Demo/groups", 30), (VIDEO, 120)]
    groups.subscription_refresh_minutes.assert_called_once_with("opaque")
    video.subscription_refresh_minutes.assert_called_once_with(None)
    manual.subscription_refresh_minutes.assert_not_called()
    groups.subscription_refresh_minutes.side_effect = ValueError()
    assert subscription_refresh_intervals(sources, item) == {VIDEO: 120}
    assert subscription_refresh_intervals(sources, replace(item, resource_binding={})) == {VIDEO: 120}
    assert subscription_refresh_intervals(sources, replace(item, resource_sources=[BT, "Demo/groups"])) == {}
    for changes in ({"state": "P"}, {"activity_key": "changed"}, {"season": 2}, {"resource_sources": [VIDEO]}):
        assert not subscription_refresh_intervals(sources, replace(item, **changes))
    user.is_active = False
    assert not subscription_refresh_intervals(sources, item)
    assert groups.subscription_refresh_minutes.call_count == video.subscription_refresh_minutes.call_count == 3


@pytest.mark.asyncio
async def test_legacy_detail_is_projected_only_for_owner(monkeypatch, sources):
    """
    本人的旧记录在详情中恢复已授权的来源和标题。普通编辑不能解绑或继承到其他季。
    """
    snapshot = SubscriptionSnapshot(
        id=17, name="剧集", type=TV, username="alice", owner_identity="owner",
        media_source=MediaSource.TMDB, media_id="102", season=1, activity_key="key",
    )
    legacy = {
        "key": {
            "target": {
                "subscription_id": 17, "owner_identity": "owner", "media_source": MediaSource.TMDB,
                "media_id": "102", "media_type": TV, "season": 1,
            },
            "group": {
                "plugin_id": "Demo", "source_id": "video", "type_id": "demo.video",
                "title": "分组", "scope_id": "opaque",
            },
        },
    }
    monkeypatch.setattr(
        "app.chain.subscribe.resources.get_configured_system_config",
        lambda: {SystemConfigKey.SubscribeResourceGroups: legacy},
    )
    repository = SimpleNamespace(async_get=AsyncMock(return_value=snapshot))
    query = SubscriptionQueryService(repository, async_repository=repository)
    detail = await subscribe.read_subscribe(snapshot.id, query, _admin(), bearer="web")
    sources.async_add.assert_not_awaited()
    assert detail.resource_sources == [BT, VIDEO]
    assert detail.resource_scope.model_dump() == {"title": "分组", "source_key": VIDEO}
    assert "opaque" not in detail.model_dump_json()
    repository.async_get.return_value = replace(snapshot, resource_sources=[VIDEO])
    other = await subscribe.read_subscribe(snapshot.id, query, _admin("other"), bearer="web")
    assert other.resource_sources is None and other.resource_scope is None
    with pytest.raises(ValueError):
        access.check_updated_sources({"resource_sources": [BT]}, snapshot, _admin(), "web")
    with pytest.raises(ValueError):
        access.check_updated_sources({"season": 2}, snapshot, _admin(), "web")


def test_update_preserves_unavailable_choices_and_does_not_rewrite_binding(sources):
    """
    失效来源可保留或移除，不能凭空加入。仅选择在线时不允许切换到洗版。
    """
    snapshot = SubscriptionSnapshot(
        id=7, name="剧集", username="alice", owner_identity="owner", type=TV,
        media_source=MediaSource.TMDB, resource_sources=[VIDEO, "Missing/video"],
    )
    options = {"resource_sources": ["Missing/video", VIDEO]}
    access.check_updated_sources(options, snapshot, _admin(), "web")
    assert options["resource_sources"] == ["Missing/video", VIDEO]
    with pytest.raises(ValueError):
        access.check_updated_sources({"best_version": 1}, snapshot, _admin(), "web")
    with pytest.raises(ValueError):
        access.check_updated_sources({"resource_sources": ["Fake/video"]}, snapshot, _admin(), "web")
    with pytest.raises(HTTPException):
        access.check_updated_sources({"resource_sources": [BT]}, snapshot, _admin("other"), "web")
    assert sources.pluginmanager.resource_registry.source_snapshot()


def test_real_subscription_update_preserves_scope_and_rejects_race(db, sources):
    """
    真实仓储读写按原顺序持久化，事件不泄露内部字段，并发绑定变更导致本次更新回滚。
    """
    row = db.add(SubscriptionRow(
        name="剧集", type=TV, username="alice", owner_identity="owner", media_source=MediaSource.TMDB.value,
        media_id="105", season=1, resource_sources=[BT], resource_binding={},
    ))
    row_id = row.id
    assert "resource_binding" not in row.to_dict()
    published = AsyncMock()

    async def write(session):
        """
        使用真实异步会话及事务发件箱执行更新，再模拟读取后绑定变更。
        """
        repository = SessionSubscriptionRepository(session)
        mutation = SubscriptionMutationService(
            repository=repository, unit_of_work=SqlAlchemyAsyncUnitOfWork(session),
            outbox=SqlAlchemyAsyncOutboxStager(session),
            dispatch_store=SqlAlchemyAsyncOutboxDispatchStore(async_session_scope), publish_modified=published,
        )
        result = await subscribe.update_subscribe(
            subscribe_in=Subscribe(id=row_id, resource_sources=[VIDEO, BT]), mutation=mutation,
            current_user=_admin(), bearer="web",
        )
        assert result.success, result.message
        saved = await repository.async_get(row_id)
        assert saved.resource_binding == {} and saved.resource_sources == [VIDEO, BT]
        with pytest.raises(TypeError):
            saved.resource_sources.append("Fake/test")
        with pytest.raises(SubscriptionSourceConflictError):
            await mutation.update(
                row_id, {"resource_sources": [BT]}, SubscriptionActor("alice", True, "owner"),
                existing=replace(saved, resource_binding={"group": "changed"}),
            )

    db.run_async_session(write)
    db.session.expire_all()
    assert db.session.get(SubscriptionRow, row_id).resource_sources == [VIDEO, BT]
    assert "resource_binding" not in str(published.await_args)
    sources.async_add.assert_not_awaited()


def test_upgrade_is_nullable_idempotent_and_reversible(monkeypatch):
    """
    旧订阅和历史不回填新默认来源，历史不保存当前分组授权。
    """
    migration = importlib.import_module("database.versions.6c11ea542d9b_subscription_sources")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        for table in ("subscribe", "subscribehistory"):
            connection.execute(sa.text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, name TEXT)"))
            connection.execute(sa.text(f"INSERT INTO {table} VALUES (1, '旧订阅')"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        migration.upgrade()
        assert connection.execute(sa.text("SELECT resource_sources, resource_binding FROM subscribe")).one() == (
            None, None,
        )
        assert connection.execute(sa.text("SELECT resource_sources FROM subscribehistory")).scalar_one() is None
        assert "resource_binding" not in {item["name"] for item in sa.inspect(connection).get_columns("subscribehistory")}
        migration.downgrade()
        assert connection.execute(sa.text("SELECT name FROM subscribe")).scalar_one() == "旧订阅"
    engine.dispose()

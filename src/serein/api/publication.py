"""Frontend policy editing keeps the existing version and confirmation checks."""

from fastapi import APIRouter,HTTPException
import asyncio
from pathlib import Path
from ..compat.publication import publication_config, publication_configured, published_policy, prepared_route_editor
from ..compat.germany.domain_policy import DomainRecallPolicy
from ..configured_models import effective_settings, EmbeddingPreparationRequired


def routes(settings,auth):
    router=APIRouter(dependencies=auth)
    domains=DomainRecallPolicy(publication_config(settings))
    publish_lock=asyncio.Lock()

    def routes_store():
        # Settings may select/prepare a model after startup. Do not open a stale
        # or unprepared embedding index while registering HTTP endpoints.
        try:
            effective=effective_settings(settings)
            route_config=publication_config(effective)['gateway']['semantic_recall_router']
            # Explicit legacy seeds and active publications remain authoritative.
            if (route_config.get('routes_path') or route_config.get('index_path')
                    or (Path(route_config['publish_dir'])/'active.json').exists()):
                return published_policy(effective)[0], None, None
            if effective.index != settings.index:
                router=published_policy(effective)[0]
                try:
                    snapshot,policy=prepared_route_editor(effective,router)
                except (KeyError, TypeError, ValueError) as exc:
                    raise HTTPException(409,'route_prepared_index_invalid') from exc
                return router,snapshot,policy
        except (EmbeddingPreparationRequired, FileNotFoundError):
            pass
        raise HTTPException(404,'route_dataset_unavailable')

    @router.get('/api/semantic-recall/routes')
    def read_routes():
        router,snapshot,_=routes_store()
        return snapshot if snapshot is not None else router.dataset_payload()

    if publication_configured(settings,'domain_recall_policy'):
        @router.get('/api/semantic-recall/domain-policies')
        def read_domains():return domains.dataset_payload()

    @router.post('/api/semantic-recall/routes/publish')
    async def publish_routes(body:dict):
        try:
            async with publish_lock:
                router,snapshot,policy=routes_store()
                return await router.publish_dataset(routes=body.get('routes'),
                    expected_dataset_version=int(body['expected_dataset_version']),confirmation=str(body.get('confirm') or ''),
                    prepared_snapshot=snapshot,prepared_policy=policy)
        except (KeyError,TypeError,ValueError) as exc:
            raise HTTPException(409 if str(exc).startswith('route_publish_version_conflict:') else 400,str(exc)) from exc

    if publication_configured(settings,'domain_recall_policy'):
        @router.post('/api/semantic-recall/domain-policies/publish')
        async def publish_domains(body:dict):
            try:
                return await domains.publish_dataset(policies=body.get('policies'),
                    expected_dataset_version=int(body['expected_dataset_version']),confirmation=str(body.get('confirm') or ''))
            except (KeyError,TypeError,ValueError) as exc:
                raise HTTPException(409 if str(exc).startswith('domain_policy_publish_version_conflict:') else 400,str(exc)) from exc

    return router

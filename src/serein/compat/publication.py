"""Preserve Germany's versioned route/domain publication contracts."""

import asyncio
import json
from pathlib import Path

from ..deployment import identity
from ..recall.routing import validate_routes
from ..semantic_setup import render_example
from .background import germany_config
from .germany.semantic_router import SemanticRecallRouter
from .germany.domain_policy import DomainRecallPolicy


class RouteEmbedding:
    def __init__(self,settings):
        from ..adapters.embedding import EmbeddingClient
        self.client=EmbeddingClient(settings.database,settings.index,**settings.embedding)
        self.model=self.client.profile['model']
        self.query_instruction=self.client.profile['query_instruction']
        self.max_chars=self.client.profile['max_chars']
        self.enabled=True

    async def embed_query(self,text):
        return (await asyncio.to_thread(self.client.query,text))['embedding']


def publication_config(settings):
    """Default publication storage belongs to this instance, never the package."""
    config=germany_config(settings)
    gateway=dict(config.get('gateway') or {})
    for key,directory in (('semantic_recall_router','semantic_recall_routes'),
                          ('domain_recall_policy','domain_recall_policies')):
        policy=dict(gateway.get(key) or {})
        path=Path(policy.get('publish_dir') or directory).expanduser()
        policy['publish_dir']=str((settings.database.parent/path).resolve())
        gateway[key]=policy
    return {**config,'gateway':gateway}


def publication_configured(settings,kind):
    config=publication_config(settings)['gateway'][kind]
    raw=germany_config(settings).get('gateway',{}).get(kind,{}) or {}
    return bool(raw.get('publish_dir') or raw.get('routes_path') or raw.get('index_path')
                or (Path(config['publish_dir'])/'active.json').exists())


def published_policy(settings):
    config=publication_config(settings)
    return SemanticRecallRouter(config,RouteEmbedding(settings)),DomainRecallPolicy(config)


def prepared_route_editor(settings,router):
    """Expose bundled authored examples without writing or re-embedding on read."""
    prepared=json.loads(Path(settings.recall['routing_file']).read_text('utf-8'))
    client=router.embedding_engine.client
    validate_routes(prepared,client.profile,client.dimension)
    source=json.loads((Path(__file__).parents[1]/'resources'/'route-examples.json').read_text('utf-8'))
    enabled=[row for row in source['routes'] if row.get('enabled',True)]
    boundaries=source.get('boundaries',[])
    if (prepared['generation']!=source['generation']
            or [(row['name'],row['action'],row['threshold'],len(row['vectors'])) for row in prepared['routes']]
            != [(row['name'],row['action'],row.get('threshold'),len(row['examples'])) for row in enabled]
            or [row['action'] for row in prepared['boundaries']]!=[row['action'] for row in boundaries]):
        raise ValueError('route_prepared_examples_mismatch')

    names=identity(settings.database)
    def utterance(text,role):
        return {'text':render_example(text,names),'role':role,'origin':'import',
                'source':'seed','status':'published'}
    routes=[{key:row[key] for key in ('name','label','action','enabled','threshold')} |
            {'utterances':[utterance(text,'typical') for text in row['examples']]
                + [utterance(item['text'],'boundary') for item in boundaries if item['route']==row['name']]}
            for row in source['routes']]
    return {'ok':True,'schema_version':1,'dataset_version':1,
            'deployment_state':'production','source_kind':'prepared',
            'routes':routes,'embedding':{**client.profile,'dimension':client.dimension},
            'index_ready':True,'index_error':'','boundary_index_ready':True,
            'boundary_example_count':len(boundaries),'indexed_boundary_example_count':len(boundaries)}, prepared['policy']


def recall_policy_data(settings):
    """Unpublished public installs keep prepared routes and saved domain choices.

    An existing manifest or explicit seed is authoritative: invalid publications
    must fail validation, rather than silently bypass their recall boundaries.
    This only reads files and the embedding profile; it never embeds or publishes.
    """
    config=publication_config(settings)
    route_config=config['gateway']['semantic_recall_router']
    published=None
    if ((Path(route_config['publish_dir'])/'active.json').exists()
            or route_config.get('routes_path') or route_config.get('index_path')):
        published=route_data(SemanticRecallRouter(config,RouteEmbedding(settings)))
    domains=DomainRecallPolicy(config)
    policies=({item['key']:item['policy'] for item in domains.dataset_payload()['policies']}
              if domains.active else None)
    return published,policies


def route_data(router):
    index,error=router._load_index()
    if error:raise ValueError(error)
    payload=router.dataset_payload()
    return {'format':'serein-query-routes-v1','profile':router.embedding_engine.client.profile,
        'dimension':index['embedding']['dimension'],'generation':str(payload['dataset_version']),
        'policy':index.get('prepared_policy') or {key:getattr(router,key) for key in ('min_score','min_margin','aggregation_top_k',
            'boundary_veto_enabled','boundary_veto_min_score','boundary_veto_max_deficit')},
        'routes':[{'name':row['name'],'action':row['action'],'threshold':row['threshold'],
            'vectors':[item['embedding'] for item in row['utterances']]} for row in index['routes']],
        'boundaries':[{'action':row['action'],'vector':row['embedding']} for row in index['boundaries']]}

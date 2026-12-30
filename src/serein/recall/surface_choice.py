"""Per-request scope and selection over the public, already eligible candidate catalog."""

from collections import defaultdict
import os
import time

from ..adapters import choice_reranker
from ..core.domains import canonical_domain
from .entities import key
from .query import compact
from .reranker_input import memory_document

USE_MIN = choice_reranker.USE_MIN


def configured(engine, query):
    if not (query.user_utterance and engine.reranker and engine.policy.choice_active):
        return None
    config = engine.policy.choice_reranker or choice_reranker.JEV
    credential = os.environ.get(config['api_key_env'], '').strip()
    return (config, credential) if credential else None


def resolve_scope(index, query, members, titles, tags, strict, expand):
    """Authored titles take priority. Only a repeated, current name can infer another Arc."""
    scope = index.resolve_query(query.text) if index else None
    scope = scope or {'intent': 'none', 'operator': 'none', 'status': 'no_scope'}
    matches = [m for m in scope.get('matches', []) if m['arc_key'] in members
               and (not strict or m['source_kind'] != 'observed')]
    by_name = defaultdict(set)
    for match in tags:
        if match['scope_eligible']:
            by_name[key(match['entity'])].add((match['owner_kind'], match['owner_id']))
    inferred = {arc for arc, owners in members.items()
                if any(len(owners & group) >= 2 for group in by_name.values())}
    named = {arc for arc, title in titles.items() if query.names_title(title)}
    named.update(m['arc_key'] for m in matches if m['source_kind'] in ('title', 'title_alias'))
    if len(named) > 1:
        topic = compact(query.search_text)
        named = {arc for arc in named if compact(titles[arc]) == topic} or named
    arcs = named or (inferred | {m['arc_key'] for m in matches})
    if not arcs or (not expand and len(arcs) > 1):
        if strict:
            scope = {**scope, 'matches': matches, 'scope_anchor': None, 'candidate_arc_keys': sorted(arcs),
                     'status': 'ambiguous_scope' if arcs else 'insufficient_scope', 'retrieval_allowed': False}
        return scope, None
    allowed = set().union(*(members[k] for k in arcs))
    anchor = min(arcs)
    if len(arcs) > 1:
        # A request-local union is only a search filter, never a real menu key.
        anchor = '__combined_arcs__'
        while anchor in members:
            anchor += '_'
        members[anchor] = allowed
    scope = {**scope, 'matches': matches, 'arc_keys': sorted(arcs), 'retrieval_allowed': True,
             'scope_anchor': {'arc_key': anchor, 'source_kind': 'named_volume' if named else 'entity_volumes'},
             'status': 'scope_only' if scope.get('intent') == 'none' else 'scoped_recall'}
    return scope, allowed if expand and not named else None


def _project(snapshot, row):
    return canonical_domain(snapshot.objects[row['owner_id']]['document']['metadata']).casefold() == 'project'


def _ref(row):
    return row['owner_kind'] + ':' + row['owner_id']


def partition(ranked, allowed, snapshot):
    inside, extra = [], []
    for row in ranked:
        if (row['owner_kind'], row['owner_id']) in allowed:
            inside.append(row)
        elif len(extra) < 2 and not _project(snapshot, row):
            extra.append({**row, 'entry_reasons': ['outside_scope_probe']})
    return inside, extra


def select(choice, query, rows, extra, snapshot, policy, remaining, result):
    """A failed request must leave the normal shortlist and score provider intact."""
    import httpx
    config, credential = choice
    relation_slot = int(any(row.get('relation_candidate') for row in rows))
    limit = min(choice_reranker.POOL_LIMIT, policy.direct_pool_limit + relation_slot)
    pool = (rows + extra)[:limit]
    explicit = next((r for r in rows if 'explicit_project' in r.get('entry_reasons', [])), None)
    if explicit and explicit not in pool:
        pool[-1] = explicit
    documents = [{'ref': _ref(row), 'is_project': _project(snapshot, row),
                  'rerank_text': memory_document(snapshot.objects[row['owner_id']]['document'],
                                                 snapshot.passages.get(row['owner_id'], []))}
                 for row in pool]
    started = time.monotonic()
    try:
        scores, choices = choice_reranker.rank(query, documents, config, credential,
                                               min(2., remaining / 2) if remaining is not None else 2.)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, OverflowError):
        result['surface_ranker'] = 'fallback'
        return None
    finally:
        result['choice_ms'] = round(1000 * (time.monotonic() - started))
    result['surface_ranker'] = 'choice'
    result['candidate_policy'].update(pool_limit=limit, final_order='primary_then_complement')
    result['candidate_retrieval'].update(candidate_count=len(pool), actual_candidate_count=len(pool),
                                         outside_probe_count=max(0, len(pool) - len(rows)))
    return pool, scores, choices


def apply(admission, choices, scores, extra):
    outside = {_ref(row) for row in extra}
    allowed = {ref for ref in admission['selected_refs']
               if ref not in outside or scores[ref] >= choice_reranker.OUTSIDE_MIN}
    selected = [ref for ref in choices if ref in allowed] if choices and choices[0] in allowed else []
    admission['selected_refs'] = selected
    for row in admission['candidates']:
        ref = row['ref']
        if ref in selected:
            row['reason'] = 'choice_primary' if ref == selected[0] else 'choice_complement'
        elif row['disposition'] == 'direct_evidence':
            reason = 'outside_scope_below_threshold' if ref not in allowed else 'choice_not_selected'
            row.update(disposition='reject', reason=reason)

"""One bounded retry for manual MCP reads, never automatic gateway recall."""

import re

from . import admission, event, scene
from .index import Search, tokens


def _single_character(search, char):
    # Existing bigram indexes omit isolated characters, even in a one-letter title.
    rows = search.reader.store.conn.execute("""
        SELECT d.id, instr(r.title, ?) > 0 AS in_title FROM documents d
        JOIN revisions r ON r.document_id=d.id AND r.number=d.revision
        WHERE d.lifecycle='active' AND d.kind IN ('event','scene')
          AND (instr(r.title, ?) OR instr(r.body_md, ?))
        ORDER BY in_title DESC, d.id""", (char, char, char))
    for key, in_title in rows:
        row = search.conn.execute("SELECT * FROM documents WHERE id=?", (key,)).fetchone()
        if row:
            yield row, 1 + in_title


def _overlap(search, terms):
    # Preserve product names and numbers. Only Han bigrams can be missing.
    pairs = {term for term in terms if re.fullmatch(r"[\u3400-\u9fff]{2}", term)}
    required = terms - pairs
    if not pairs or len(terms) > 64:
        return

    def expression(words, operator):
        return operator.join('"' + word + '"' for word in sorted(words))

    # Short phrases require all pairs. Let FTS discard weak matches before reading text.
    if len(pairs) < 4:
        rows = search.conn.execute("""
            SELECT d.* FROM terms JOIN documents d ON d.id=terms.id
            WHERE terms MATCH ? AND d.kind IN ('event','scene')
            ORDER BY bm25(terms,0,3,1),d.id""", (expression(terms, ' AND '),))
        for row in rows:
            yield row, 1.
        return
    match = '(' + expression(pairs, ' OR ') + ')'
    if required:
        match += ' AND ' + expression(required, ' AND ')
    rows = search.conn.execute("""
        SELECT d.*, terms.title, terms.body, -bm25(terms,0,3,1) AS relevance
        FROM terms JOIN documents d ON d.id=terms.id
        WHERE terms MATCH ? AND d.kind IN ('event','scene')""", (match,))
    ranked = []
    for row in rows:
        present = set(row['title'].split()) | set(row['body'].split())
        count = len(pairs & present)
        if count / len(pairs) >= .75:
            indexed = {key: row[key] for key in ('id', 'kind', 'stamp')}
            ranked.append((count, row['relevance'], indexed))
    ranked.sort(key=lambda item: (-item[0], -item[1], item[2]['id']))
    for count, _, row in ranked:
        yield row, count / len(pairs)


def chinese_matches(settings, query, policy, rejected, limit):
    """Supplement an empty manual lookup only. Keep the original query for access checks."""
    text = query.search_text.strip(' \t\n？?。！!「」“”《》"')
    if not re.search(r'[\u3400-\u9fff]', text):
        return []
    single = len(text) == 1
    core = re.sub(r'^(?:请(?:帮我查一下|问)|帮我查一下|还记得)?(?:我的|我们的|你的)?', '', text)
    core = re.sub(r'(?:是什么|在哪里|在哪儿|在哪|有哪些|是啥|怎么回事)?[呢吗呀啊]?$', '', core)
    terms = set(tokens(core))
    if not single and (not terms or (len(terms) < 4 and terms == set(tokens(text)))):
        return []
    hits = []
    with Search(settings.database, settings.index) as search:
        rows = _single_character(search, text) if single else _overlap(search, terms)
        for row, score in rows:
            obj = search.checked_document(row, 'surface', rejected)
            if obj is None:
                continue
            hit = {'id': row['id'], 'kind': row['kind'], 'score': score, 'object': obj,
                   'method': 'character' if single else 'bigram_overlap'}
            reason = scene.domain_rejection(obj['document'], query, policy)
            if reason or admission.decide(hit, query, policy)[0] != 'lookup':
                rejected[reason or 'explicitly_excluded'] += 1
                continue
            hits.append({**event.annotate(hit), 'admission': 'explicit_lookup_candidate'})
            if len(hits) >= min(limit, policy.candidate_limit):
                break
    return hits


def fallback_lookup(engine, query, primary, options):
    """Keep one engine/configuration snapshot and preserve all primary failures."""
    if (options.get("mode", "surface") != "surface" or options.get("intent", "direct") != "direct"
            or primary.get("selected_refs") or primary.get("context")
            or primary.get("reranker_error") or primary.get("error")):
        return primary
    status = primary.get("status")
    route_skip = (status == "skipped" and primary.get("reason") == "published_skip_route"
                  and primary.get("routing", {}).get("action") == "skip")
    if status != "no_match" and not route_skip:
        return primary
    result = engine.run(query, **{**options, "mode": "lookup", "method": "lexical",
                                 "min_cosine": None, "surface_only": True})
    return {**result, "manual_fallback": {
        "method": "lexical", "mode": "lookup", "visibility": "surface_eligible",
        "primary_status": status, "primary_method": primary.get("method"),
        "primary_reason": primary.get("reason"),
        "primary_suppressed": primary.get("suppressed", {}),
    }}

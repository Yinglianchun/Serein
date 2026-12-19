"""Synthetic declared bridges for bounded joint Event review."""

import copy

import pytest

from serein.extensions.pipeline_continuity import (
    bounded_components, validate_bridge_owners, validate_continuations,
)
from serein.extensions.pipeline_latest import normalize_event_curator_output


def _component(track, messages, bridge=None):
    units = [{'unit_root_message_id': item['id'], 'source_message_ids': [item['id']],
              'track_id': item['track_id'], 'session_id': 1,
              'routing_role': 'bridge' if item['id'] == bridge else 'primary_activity'}
             for item in messages]
    edges = [{'unit_root_message_id': bridge, 'track_id': 'b', 'relation': 'bridge'}] if bridge else []
    return {'track_ids': [track], 'messages': messages, 'context_messages': messages,
            'memberships': units, 'context_edges': edges,
            'track_cards': [{'track_id': track}], 'parked_context_source_ids': [],
            'context_session_ids': [1], 'base_event_candidates': [],
            'base_event_candidate_overflow': []}


def chain_review(direct=False):
    # A--B--C is one bounded review. The output order is A, C, B.
    tracks = 'aabbc' + ('a' if direct else '')
    bridges = {2: 'b', 4: 'c'}
    if direct:
        bridges[6] = 'c'
    messages = [{'id': i, 'track_id': track, 'session_id': 1, 'role': 'user',
                 'content': f'Original {i}', 'created_at': f'2026-01-01T00:0{i}:00Z'}
                for i, track in enumerate(tracks, 1)]
    parts = []
    for track in 'abc':
        part = _component(track, [m for m in messages if track in (m['track_id'], bridges.get(m['id']))])
        for unit in part['memberships']:
            root = unit['unit_root_message_id']
            if root in bridges:
                unit['routing_role'] = 'bridge'
                part['context_edges'].append({'unit_root_message_id': root,
                                              'track_id': bridges[root], 'relation': 'bridge'})
        parts.append(part)
    component, = bounded_components(parts)
    owners = [[1, 2], [4, 5], [2, 3, 4]]
    if direct:
        owners[0].append(6)
        owners[1].append(6)
    proposal = {'events': [{'action': 'create', 'primary_track_id': track, 'base_event_ids': [],
                            'owned_unit_roots': roots} for track, roots in zip('acb', owners)],
        'skip_unit_roots': [], 'defer_unit_roots': [], 'decision_review': {
            'events': [{'event_index': i, 'reason': f'Activity {i}'} for i in range(3)],
            'boundaries': [boundary(1, 2, 5, 3)], 'dispositions': [], 'continuations': []}}
    return component, proposal


def boundary(left, right, *sources):
    return {'left_event_index': left, 'right_event_index': right, 'reason': 'Different activities',
            'evidence': [{'source_message_id': i, 'quote': f'Original {i}'} for i in sources]}


def test_array_adjacency_alone_does_not_require_indirect_cross_track_evidence():
    from serein.extensions.pipeline_latest import build_event_track_curator_prompt
    component, proposal = chain_review()
    plan = normalize_event_curator_output(proposal, component)
    assert [event['source_message_ids'] for event in plan['events']] == [[1, 2], [4, 5], [2, 3, 4]]
    assert '仅经第三条 Track' in build_event_track_curator_prompt('2026-01-01', component)
    # Old complete receipts remain valid, and voluntary evidence is still checked.
    proposal['decision_review']['boundaries'].append(boundary(0, 1, 1, 5))
    assert normalize_event_curator_output(proposal, component)['events'] == plan['events']
    proposal['decision_review']['boundaries'][-1]['evidence'].pop()
    with pytest.raises(ValueError, match='boundaries'):
        normalize_event_curator_output(proposal, component)


def test_reverse_direct_bridge_and_whole_source_ownership_still_required():
    component, proposal = chain_review()
    proposal['decision_review']['boundaries'].clear()
    with pytest.raises(ValueError, match='boundaries'):
        normalize_event_curator_output(proposal, component)
    proposal['decision_review']['boundaries'].append(boundary(1, 2, 5, 3))
    proposal['events'][1]['owned_unit_roots'].remove(4)
    with pytest.raises(ValueError, match='Missing bridge ownership'):
        normalize_event_curator_output(proposal, component)


def test_direct_bridge_closing_a_triangle_still_requires_evidence_after_exclusion():
    component, proposal = chain_review(direct=True)
    # The edge was not needed to form the joint group. Even if only A owns
    # the last bridge, the declared A-C link still requires a boundary.
    proposal['events'][1]['owned_unit_roots'].remove(6)
    proposal['decision_review']['bridge_exclusions'] = [{
        'unit_root_message_id': 6, 'excluded_track_id': 'c', 'reason': 'Only A uses this transition',
        'evidence': [{'source_message_id': 6, 'quote': 'Original 6'}]}]
    with pytest.raises(ValueError, match='boundaries'):
        normalize_event_curator_output(proposal, component)
    proposal['decision_review']['boundaries'].append(boundary(0, 1, 1, 5))
    plan = normalize_event_curator_output(proposal, component)
    assert [event['source_message_ids'] for event in plan['events']] == [[1, 2, 6], [4, 5], [2, 3, 4]]


def test_indirect_neighbours_do_not_remove_interleaved_same_track_boundary():
    component, proposal = chain_review()
    extra = {**component['messages'][0], 'id': 7, 'content': 'Original 7'}
    component['messages'].append(extra)
    component['context_messages'].append(extra)
    component['memberships'].append({**component['memberships'][0],
                                     'unit_root_message_id': 7, 'source_message_ids': [7]})
    proposal['events'].insert(2, {**proposal['events'][0], 'owned_unit_roots': [7]})
    review = proposal['decision_review']
    review['events'].append({'event_index': 3, 'reason': 'Another activity'})
    review['boundaries'] = [boundary(2, 3, 7, 3)]
    with pytest.raises(ValueError, match='boundaries'):
        normalize_event_curator_output(proposal, component)
    review['boundaries'].append(boundary(0, 2, 1, 7))
    assert len(normalize_event_curator_output(proposal, component)['events']) == 4


def test_indirect_boundary_exemption_keeps_the_whole_bridge_unit():
    from serein.extensions.pipeline_latest import _expand_compact_event_curator_output
    component, proposal = chain_review()
    tail = {**component['messages'][3], 'id': 6, 'role': 'assistant', 'content': 'Transition follow-up'}
    component['messages'].append(tail)
    component['context_messages'].append(tail)
    component['memberships'][3]['source_message_ids'].append(6)
    plan = normalize_event_curator_output(proposal, component)
    for event in plan['events'][1:]:
        assert {4, 6} <= set(event['source_message_ids'])
    review = proposal.pop('decision_review')
    expanded = _expand_compact_event_curator_output(proposal, component)
    expanded['decision_review'] = review
    bindings = expanded['events'][1]['source_bindings']
    bindings.remove(next(row for row in bindings if row['source_message_id'] == 6))
    with pytest.raises(ValueError, match='atomic dialogue unit'):
        normalize_event_curator_output(expanded, component)


def test_declared_bridge_joins_two_tracks_but_needs_source_backed_continuation():
    messages = [{'id': 1, 'track_id': 'a', 'session_id': 1, 'content': 'Check the map.', 'created_at': '2026-01-01T00:00:00Z'},
                {'id': 2, 'track_id': 'a', 'session_id': 1, 'content': 'The route is clear; now inspect the sign.', 'created_at': '2026-01-01T00:01:00Z'},
                {'id': 3, 'track_id': 'b', 'session_id': 1, 'content': 'The sign has the same route.', 'created_at': '2026-01-01T00:02:00Z'}]
    left = _component('a', messages[:2], 2)
    right = _component('b', [messages[1], messages[2]], 2)
    joined = bounded_components([left, right])
    assert len(joined) == 1
    component = joined[0]
    assert component['track_ids'] == ['a', 'b']
    plan = {'events': [{'primary_track_id': 'a', 'source_message_ids': [1, 2, 3]}]}
    review = {'continuations': [{'event_index': 0, 'left_track_id': 'a', 'right_track_id': 'b',
                                 'bridge_unit_root': 2, 'reason': 'The sign follows the map check',
                                 'evidence': [{'source_message_id': 2, 'quote': 'now inspect the sign'},
                                              {'source_message_id': 3, 'quote': 'same route'}]}]}
    validate_continuations(review, plan, component)
    broken = copy.deepcopy(review)
    broken['continuations'][0]['evidence'][1]['quote'] = 'other route'
    with pytest.raises(ValueError, match='verbatim'):
        validate_continuations(broken, plan, component)


def test_unbridged_and_oversized_components_remain_separate():
    one = _component('a', [{'id': 1, 'track_id': 'a', 'session_id': 1,
                            'content': 'A' * 120_001, 'created_at': '2026-01-01T00:00:00Z'},
                           {'id': 2, 'track_id': 'a', 'session_id': 1,
                            'content': 'Bridge', 'created_at': '2026-01-01T00:01:00Z'}], 2)
    two = _component('b', [{'id': 2, 'track_id': 'a', 'session_id': 1,
                            'content': 'Bridge', 'created_at': '2026-01-01T00:01:00Z'},
                           {'id': 3, 'track_id': 'b', 'session_id': 1,
                            'content': 'B', 'created_at': '2026-01-01T00:02:00Z'}], 2)
    assert len(bounded_components([one, two])) == 2
    one['context_edges'] = []
    two['context_edges'] = []
    one['messages'][0]['content'] = 'A'
    assert len(bounded_components([one, two])) == 2


def test_bridge_owner_is_explicit_or_excluded_with_verbatim_evidence():
    messages = [
        {'id': 1, 'track_id': 'a', 'session_id': 1, 'role': 'user',
         'content': 'Compare the two notebook covers.', 'created_at': '2026-01-01T00:00:00Z'},
        {'id': 2, 'track_id': 'a', 'session_id': 1, 'role': 'user',
         'content': 'Use the same paper to sketch a label.', 'created_at': '2026-01-01T00:01:00Z'},
        {'id': 3, 'track_id': 'b', 'session_id': 1, 'role': 'assistant',
         'content': 'A small label fits the cover.', 'created_at': '2026-01-01T00:02:00Z'},
    ]
    component = bounded_components([_component('a', messages[:2], 2),
                                    _component('b', messages[1:], 2)])[0]
    output = {'events': [
        {'primary_track_id': 'a', 'source_bindings': [{'source_message_id': 1}]},
        {'primary_track_id': 'b', 'source_bindings': [
            {'source_message_id': 2}, {'source_message_id': 3}]},
    ]}
    with pytest.raises(ValueError, match='Missing bridge ownership decision'):
        validate_bridge_owners(output, component)
    exclusion = {'unit_root_message_id': 2, 'excluded_track_id': 'a',
                 'reason': 'The label starts a separate activity',
                 'evidence': [{'source_message_id': 2, 'quote': 'sketch a label'}]}
    validate_bridge_owners(output, component, {'bridge_exclusions': [exclusion]})
    invented = copy.deepcopy(exclusion)
    invented['evidence'][0]['quote'] = 'not in the original'
    with pytest.raises(ValueError, match='verbatim'):
        validate_bridge_owners(output, component, {'bridge_exclusions': [invented]})
    output['events'][0]['source_bindings'].append({'source_message_id': 2})
    validate_bridge_owners(output, component, {'bridge_exclusions': []})


@pytest.fixture
def bridge_exclusion_case():
    component = {
        'memberships': [{'unit_root_message_id': 2, 'source_message_ids': [2],
                         'track_id': 'a', 'routing_role': 'bridge'}],
        'context_edges': [{'unit_root_message_id': 2, 'track_id': 'b', 'relation': 'bridge'}],
        'messages': [{'id': 2, 'content': 'Use the same paper to sketch a label.'}],
    }
    output = {'events': [
        {'primary_track_id': 'a', 'source_bindings': [{'source_message_id': 1}]},
        {'primary_track_id': 'b', 'source_bindings': [
            {'source_message_id': 2}, {'source_message_id': 3}]},
    ]}
    exclusion = {'unit_root_message_id': 2, 'excluded_track_id': 'a',
                 'reason': 'The label starts a separate activity',
                 'evidence': [{'source_message_id': 2, 'quote': 'sketch a label'}]}
    return component, output, exclusion


@pytest.mark.parametrize('state', ['both_own', 'neither_owns', 'one_event', 'no_events'])
def test_no_missing_bridge_side_requests_empty_exclusions_without_changing_owners(bridge_exclusion_case, state):
    component, output, exclusion = bridge_exclusion_case
    if state == 'both_own':
        output['events'][0]['source_bindings'].append({'source_message_id': 2})
    elif state == 'neither_owns':
        output['events'][1]['source_bindings'] = [{'source_message_id': 3}]
    elif state == 'one_event':
        output['events'] = output['events'][1:]
    else:
        output['events'] = []
    before = copy.deepcopy(output)
    with pytest.raises(ValueError) as error:
        validate_bridge_owners(output, component, {'bridge_exclusions': [exclusion]})
    message = str(error.value)
    assert "Unexpected bridge exclusion (2, 'a')" in message
    assert 'Event ownership are []' in message
    assert 'No missing side' in message and 'bridge_exclusions: []' in message
    assert 'Do not create an Event or change ownership' in message
    assert output == before
    validate_bridge_owners(output, component, {'bridge_exclusions': []})
    validate_bridge_owners(output, component, {})
    assert output == before


@pytest.mark.parametrize('root,track', [(2, 'b'), (2, 'unknown'), (999, 'a')])
def test_wrong_bridge_exclusion_reports_the_required_pair(bridge_exclusion_case, root, track):
    component, output, exclusion = bridge_exclusion_case
    exclusion.update(unit_root_message_id=root, excluded_track_id=track)
    with pytest.raises(ValueError) as error:
        validate_bridge_owners(output, component, {'bridge_exclusions': [exclusion]})
    message = str(error.value)
    assert repr((root, track)) in message
    assert "Event ownership are [(2, 'a')]" in message
    assert 'Remove this extra exclusion entry' in message
    assert 'No missing side' not in message


def test_duplicate_bridge_exclusion_identifies_the_duplicate(bridge_exclusion_case):
    component, output, exclusion = bridge_exclusion_case
    with pytest.raises(ValueError, match=r"Duplicate bridge exclusion \(2, 'a'\)"):
        validate_bridge_owners(output, component, {'bridge_exclusions': [exclusion, exclusion]})


@pytest.mark.parametrize('root,track', [('2', 'a'), (True, 'a'), (2, ['a'])])
def test_bridge_exclusion_id_types_have_a_separate_error(bridge_exclusion_case, root, track):
    component, output, exclusion = bridge_exclusion_case
    exclusion.update(unit_root_message_id=root, excluded_track_id=track)
    with pytest.raises(ValueError, match='integer unit_root_message_id and string excluded_track_id'):
        validate_bridge_owners(output, component, {'bridge_exclusions': [exclusion]})


def test_missing_bridge_exclusion_reports_the_pair_and_available_decisions(bridge_exclusion_case):
    component, output, _ = bridge_exclusion_case
    with pytest.raises(ValueError) as error:
        validate_bridge_owners(output, component, {})
    message = str(error.value)
    assert "Missing bridge ownership decision for [(2, 'a')]" in message
    assert 'share the whole unit' in message and 'decision_review.bridge_exclusions' in message


def test_compact_curator_does_not_add_a_second_bridge_owner():
    messages = [
        {'id': 1, 'track_id': 'a', 'session_id': 1, 'role': 'user',
         'content': 'Compare the covers.', 'created_at': '2026-01-01T00:00:00Z'},
        {'id': 2, 'track_id': 'a', 'session_id': 1, 'role': 'user',
         'content': 'Now make a label.', 'created_at': '2026-01-01T00:01:00Z'},
        {'id': 3, 'track_id': 'b', 'session_id': 1, 'role': 'assistant',
         'content': 'The label can be blue.', 'created_at': '2026-01-01T00:02:00Z'},
    ]
    component = bounded_components([_component('a', messages[:2], 2),
                                    _component('b', messages[1:], 2)])[0]
    proposal = {'events': [
        {'action': 'create', 'base_event_ids': [], 'primary_track_id': 'a', 'owned_unit_roots': [1]},
        {'action': 'create', 'base_event_ids': [], 'primary_track_id': 'b', 'owned_unit_roots': [2, 3]},
    ], 'skip_unit_roots': [], 'defer_unit_roots': [],
        'decision_review': {'events': [{'event_index': 0, 'reason': 'Cover comparison'},
                                      {'event_index': 1, 'reason': 'Label design'}],
                            'boundaries': [{'left_event_index': 0, 'right_event_index': 1,
                                            'reason': 'A new design task',
                                            'evidence': [{'source_message_id': 1, 'quote': 'Compare the covers'},
                                                         {'source_message_id': 3, 'quote': 'label can be blue'}]}],
                            'dispositions': [], 'continuations': []}}
    with pytest.raises(ValueError, match='Missing bridge ownership decision'):
        normalize_event_curator_output(proposal, component)
    proposal['decision_review']['bridge_exclusions'] = [{
        'unit_root_message_id': 2, 'excluded_track_id': 'a',
        'reason': 'The message only opens label design',
        'evidence': [{'source_message_id': 2, 'quote': 'Now make a label'}],
    }]
    plan = normalize_event_curator_output(proposal, component)
    assert plan['events'][0]['source_message_ids'] == [1]
    assert plan['events'][1]['source_message_ids'] == [2, 3]


def test_shared_bridge_protection_defers_both_joint_events():
    messages = [
        {'id': 1, 'track_id': 'a', 'session_id': 1, 'role': 'user',
         'content': 'Check the notebook cover.', 'created_at': '2026-01-01T00:00:00Z'},
        {'id': 2, 'track_id': 'a', 'session_id': 1, 'role': 'user',
         'content': 'The cover is checked; now make a label.', 'created_at': '2026-01-01T00:01:00Z'},
        {'id': 3, 'track_id': 'b', 'session_id': 1, 'role': 'assistant',
         'content': 'The label can be blue.', 'created_at': '2026-01-01T00:02:00Z'},
    ]
    component = bounded_components([_component('a', messages[:2], 2),
                                    _component('b', messages[1:], 2)])[0]
    component['context_messages'].append({**messages[0], 'id': 10,
                                          'content': 'An earlier cover check.'})
    component['base_event_candidates'] = [{
        'event_id': 'old-cover', 'primary_track_id': 'a', 'session_ids': [1],
        'source_message_ids': [10], 'predecessor_event_ids': [],
        'active': True, 'protected': True,
    }]
    proposal = {'events': [
        {'action': 'extend', 'base_event_ids': ['old-cover'],
         'primary_track_id': 'a', 'owned_unit_roots': [1, 2]},
        {'action': 'create', 'base_event_ids': [],
         'primary_track_id': 'b', 'owned_unit_roots': [2, 3]},
    ], 'skip_unit_roots': [], 'defer_unit_roots': [],
        'decision_review': {'events': [{'event_index': 0, 'reason': 'Cover check'},
                                      {'event_index': 1, 'reason': 'Label design'}],
                            'boundaries': [{'left_event_index': 0, 'right_event_index': 1,
                                            'reason': 'Separate label task',
                                            'evidence': [{'source_message_id': 1,
                                                          'quote': 'Check the notebook cover'},
                                                         {'source_message_id': 3,
                                                          'quote': 'label can be blue'}]}],
                            'dispositions': [], 'continuations': []}}
    plan = normalize_event_curator_output(proposal, component)
    assert plan['events'] == []
    assert set(plan['defer_source_message_ids']) == {1, 2, 3}

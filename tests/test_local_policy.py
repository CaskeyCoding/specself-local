"""Policy tests use synthetic authored Markdown only."""
import hashlib
import json
from pathlib import Path

import pytest

from server.corpus import CorpusError, CorpusReader, ExposurePolicy
from server.snapshot import SnapshotPath
from server._vendor import kit_validate

PRINCIPLE = '''---
title: Synthetic sample
status: active
kind: aspirational
domain: core
confidence: low
serves: []
created: 2026-10-10
last_reviewed: 2026-10-10
ended_on:
supersedes: []
custom: unchanged
---
# Synthetic sample
## Why
Example only.
## Evidence
## Falsification
Example only.
## Tensions
Example only.
'''
JOURNAL = '---\ndate: 2026-10-10\ntier: daily\n---\nSynthetic journal.\n'


def put(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode('utf-8'))


@pytest.mark.parametrize('selector', [
    '../private.md', '/vision.md', 'C:/vision.md', r'principles\core\x.md',
    'principles/core/x.md:secret', 'principles/core/con.md', 'principles/core/A.md',
    'principles/core/x.md.', '.auth/token.md', 'signals/a.md', 'journal/.private.md',
    'principles/core/é.md', 'principles/core/x.json', 'principles/unknown/x.md',
    'principles/core/x/../a.md', 'principles/core/nul.md',
])
def test_unsupported_selectors_rejected(selector):
    with pytest.raises(CorpusError):
        ExposurePolicy([selector])


def test_empty_selection_never_discovers(tmp_path):
    put(tmp_path, 'principles/core/sample.md', PRINCIPLE)
    reader = CorpusReader(tmp_path, ExposurePolicy([]))
    assert reader.list_principles() == []
    assert reader.get_vision() is None
    assert reader.recent_journal() == []


def test_selected_markdown_and_metadata_preserved(tmp_path):
    put(tmp_path, 'principles/core/sample.md', PRINCIPLE)
    put(tmp_path, 'principles/core/private.md', 'PRIVATE MALFORMED CONTENT')
    reader = CorpusReader(tmp_path, ExposurePolicy(['principles/core/sample.md']))
    assert reader.validate_snapshot()['valid']
    result = reader.get_principle('sample')
    assert result['markdown'] == PRINCIPLE
    assert result['metadata']['custom'] == 'unchanged'
    assert result['content_origin'] == 'user-data'
    assert reader.get_principle('private') is None


def test_journal_requires_selection_and_date(tmp_path):
    put(tmp_path, 'journal/day.md', JOURNAL)
    with pytest.raises(CorpusError):
        ExposurePolicy(['journal/day.md'])
    for since in ['2026-02-30', 'yesterday', '20261010', True]:
        with pytest.raises(CorpusError):
            ExposurePolicy(['journal/day.md'], since)
    old = CorpusReader(tmp_path, ExposurePolicy(['journal/day.md'], '2026-10-11'))
    assert old.recent_journal() == []
    current = CorpusReader(tmp_path, ExposurePolicy(['journal/day.md'], '2026-10-10'))
    assert len(current.recent_journal()) == 1
    for limit in [True, 0, 21, '10', 1.5]:
        with pytest.raises(CorpusError):
            current.recent_journal(limit)


def test_duplicate_ids_and_budget_rejected():
    for paths in [
        ['principles/core/a.md', 'principles/work/a.md'],
        ['vision.md', 'vision.md'],
        [f'journal/x{i}.md' for i in range(101)],
    ]:
        with pytest.raises(CorpusError):
            ExposurePolicy(paths, '2026-10-10')


def test_canonical_validator_equivalence_and_reference_denial(tmp_path):
    rel = 'principles/core/sample.md'
    put(tmp_path, rel, PRINCIPLE)
    direct = kit_validate.validate(tmp_path)
    memory = kit_validate.validate(SnapshotPath({rel: PRINCIPLE.encode()}))
    assert memory == direct
    # Valid partial selection with serves: [vision] emits a structured warning
    # while still refusing to read unselected vision.md from disk.
    put(tmp_path, rel, PRINCIPLE.replace('serves: []', 'serves: [vision]'))
    put(tmp_path, 'vision.md', 'PRIVATE UNSELECTED CONTENT')
    reader = CorpusReader(tmp_path, ExposurePolicy([rel]))
    report = reader.validate_snapshot()
    assert report['valid'] is True
    assert any('unselected artifact' in w for w in report['warnings'])
    assert reader.get_vision() is None
    assert len(reader.list_principles()) == 1
    assert 'PRIVATE' not in json.dumps(report)
    # Malformed refs (not valid external ref syntax) still fail closed.
    put(tmp_path, rel, PRINCIPLE.replace('serves: []', 'serves: [not-a-valid-ref]'))
    bad_reader = CorpusReader(tmp_path, ExposurePolicy([rel]))
    assert bad_reader.validate_snapshot()['valid'] is False
    with pytest.raises(CorpusError):
        bad_reader.list_principles()


@pytest.mark.parametrize('content', [
    PRINCIPLE.replace('2026-10-10', '2026-02-30'),
    PRINCIPLE.replace('status: active', 'status: PRIVATE-SECRET'),
    PRINCIPLE.replace('status: active', 'status: [invalid]'),
    PRINCIPLE.replace('## Why', '## Missing'),
])
def test_invalid_selected_content_fails_closed(tmp_path, content):
    put(tmp_path, 'principles/core/sample.md', content)
    reader = CorpusReader(tmp_path, ExposurePolicy(['principles/core/sample.md']))
    assert not reader.validate_snapshot()['valid']
    assert 'PRIVATE-SECRET' not in json.dumps(reader.validate_snapshot())
    with pytest.raises(CorpusError):
        reader.get_principle('sample')


def test_vendor_digest_is_pinned():
    vendor = Path(__file__).parents[1] / 'server' / '_vendor'
    provenance = json.loads((vendor / 'provenance.json').read_text())
    assert hashlib.sha256((vendor / 'kit_validate.py').read_bytes()).hexdigest() == provenance['sha256']


def test_no_ambient_source_fallback(monkeypatch):
    from server import tools_corpus
    monkeypatch.setattr(tools_corpus, '_reader', None)
    monkeypatch.setenv('SPECSELF_CORPUS_DIR', 'unused')
    monkeypatch.setenv('CORPUS_BUCKET', 'unused')
    with pytest.raises(CorpusError):
        tools_corpus.get_reader()


def test_snapshot_does_not_change_or_expose_internal_mutable_state(tmp_path):
    path = 'principles/core/sample.md'
    put(tmp_path, path, PRINCIPLE)
    reader = CorpusReader(tmp_path, ExposurePolicy([path]))
    put(tmp_path, path, 'Later edit')
    result = reader.get_principle('sample')
    result['metadata']['custom'] = 'caller mutation'
    assert reader.get_principle('sample')['markdown'] == PRINCIPLE
    assert reader.get_principle('sample')['metadata']['custom'] == 'unchanged'


def test_embedded_quotes_in_invalid_values_are_redacted(tmp_path):
    put(tmp_path, 'principles/core/sample.md', PRINCIPLE.replace('status: active', "status: secret'INNER-secret'end"))
    reader = CorpusReader(tmp_path, ExposurePolicy(['principles/core/sample.md']))
    assert 'secret' not in json.dumps(reader.validate_snapshot())


def test_invalid_utf8_is_explicit_failure(tmp_path):
    put(tmp_path, 'principles/core/sample.md', PRINCIPLE)
    (tmp_path / 'principles/core/sample.md').write_bytes(b'\xff\xfe')
    with pytest.raises(CorpusError, match='could not be read safely'):
        CorpusReader(tmp_path, ExposurePolicy(['principles/core/sample.md']))


def test_warning_dates_are_redacted(tmp_path):
    put(tmp_path, 'principles/core/sample.md', PRINCIPLE.replace('last_reviewed: 2026-10-10', 'last_reviewed: 2001-01-01'))
    report = CorpusReader(tmp_path, ExposurePolicy(['principles/core/sample.md'])).validate_snapshot()
    assert report['warnings']
    assert '2001-01-01' not in json.dumps(report)
    assert 'last_reviewed' in json.dumps(report)


@pytest.mark.parametrize('pattern', ['**/' * 1500 + 'sample', '**/' * 100 + '*'])
def test_deep_reference_patterns_fail_with_bounded_validation_result(tmp_path, pattern):
    put(tmp_path, 'principles/core/sample.md', PRINCIPLE.replace('serves: []', f'serves: [principle:{pattern}]'))
    reader = CorpusReader(tmp_path, ExposurePolicy(['principles/core/sample.md']))
    assert not reader.validate_snapshot()['valid']
    with pytest.raises(CorpusError):
        reader.list_principles()


def test_branching_pattern_match_is_iterative():
    memory = SnapshotPath({'principles/core/sample.md': PRINCIPLE.encode()})
    assert len(list(memory.glob('**/' * 50 + '*.md'))) == 1


GOAL = '''---
title: Ship v1
status: active
horizon: 6-12mo
serves: [vision]
created: 2026-01-01
target_date: 2026-12-31
last_reviewed: 2026-01-01
ended_on:
---
# Ship v1
## Success criteria (falsifiable)
- [ ] First release shipped
'''

AREA = '''---
title: Health
status: active
horizon: ongoing
serves: [vision]
created: 2026-01-01
last_reviewed: 2026-10-01
ended_on:
---
# Health
'''

PROJECT = '''---
title: Build demo
status: active
horizon: 1-3mo
serves: []
created: 2026-01-01
target_date: 2026-11-01
last_reviewed: 2026-10-01
last_moved: 2026-09-01
ended_on:
---
# Build demo
'''

HABIT = '''---
title: Weekly review
status: active
cadence: weekly
serves: []
created: 2026-01-01
last_reviewed: 2026-10-01
ended_on:
---
# Weekly review
'''

REVEALED = '''---
title: Sleep before output
status: active
kind: revealed
domain: health
confidence: high
serves: []
created: 2025-01-01
last_reviewed: 2026-10-01
ended_on:
supersedes: []
---
# Sleep before output
## Why
Energy sustains focus.
## Evidence
- 2025-02-01 — went to bed early before launch.
## Falsification
Chronic late nights.
## Tensions
Deadlines vs recovery.
'''


def test_horizons_and_coherence_summary(tmp_path):
    from datetime import date
    put(tmp_path, 'goals/ship-v1.md', GOAL)
    put(tmp_path, 'areas/health.md', AREA)
    put(tmp_path, 'projects/build-demo.md', PROJECT)
    put(tmp_path, 'habits/weekly-review.md', HABIT)
    put(tmp_path, 'principles/health/sleep.md', REVEALED)
    policy = ExposurePolicy([
        'goals/ship-v1.md', 'areas/health.md', 'projects/build-demo.md',
        'habits/weekly-review.md', 'principles/health/sleep.md',
    ])
    reader = CorpusReader(tmp_path, policy, today=date(2026, 10, 15))
    assert reader.validate_snapshot()['valid'] is True
    assert reader.list_goals()[0]['id'] == 'ship-v1'
    assert reader.get_goal('ship-v1')['markdown'] == GOAL
    assert reader.list_areas()[0]['id'] == 'health'
    assert reader.get_area('health')['markdown'] == AREA
    assert reader.list_projects()[0]['id'] == 'build-demo'
    assert reader.get_project('build-demo')['markdown'] == PROJECT
    assert reader.list_habits()[0]['id'] == 'weekly-review'
    assert reader.get_habit('weekly-review')['markdown'] == HABIT

    coherence = reader.get_coherence(stale_days=90, stalled_days=7, project_ceiling=1, goal_ceiling=1)
    assert coherence['advisory_only'] is True
    assert coherence['counts'] == {
        'principles': 1, 'vision': 0, 'goals': 1, 'areas': 1,
        'projects': 1, 'habits': 1, 'journal': 0,
    }
    orphan_ids = {(o['type'], o['id'], o['reason']) for o in coherence['orphans']}
    assert ('project', 'build-demo', 'empty_serves') in orphan_ids
    assert ('habit', 'weekly-review', 'empty_serves') in orphan_ids
    assert ('goal', 'ship-v1', 'unselected_upward_ref') in orphan_ids
    assert coherence['capacity']['active_projects'] == 1
    assert coherence['capacity']['stalled_projects'][0]['id'] == 'build-demo'
    assert any(s['type'] == 'goal' and s['id'] == 'ship-v1' for s in coherence['stale'])
    assert coherence['revealed_drift'] == [{'id': 'sleep', 'latest_evidence': '2025-02-01'}]
    assert coherence['contradiction_check'] == 'deferred_to_human_session'
    assert coherence['external_ref_warnings']


def test_starter_layout_and_prefixed_selectors(tmp_path):
    put(tmp_path, 'your-life/principles/core/sample.md', PRINCIPLE)
    auto = CorpusReader(tmp_path, ExposurePolicy(['principles/core/sample.md']), layout='auto')
    assert auto.resolved_layout == 'starter'
    assert auto.get_principle('sample')['markdown'] == PRINCIPLE
    prefixed = CorpusReader(tmp_path, ExposurePolicy(['your-life/principles/core/sample.md']), layout='auto')
    assert prefixed.resolved_layout == 'starter'
    assert prefixed.get_principle('sample')['markdown'] == PRINCIPLE
    with pytest.raises(CorpusError):
        CorpusReader(tmp_path, ExposurePolicy(['principles/core/sample.md']), layout='flat')
    with pytest.raises(CorpusError):
        CorpusReader(tmp_path, ExposurePolicy(['your-life/principles/core/sample.md']), layout='flat')
    with pytest.raises(CorpusError):
        ExposurePolicy(['your-life/vision.md', 'principles/core/sample.md'])


def test_journal_days_and_policy_file_manifest(tmp_path):
    from datetime import date
    from server.corpus import load_policy_file

    put(tmp_path, 'journal/old.md', '---\ndate: 2026-09-01\ntier: daily\n---\nOld.\n')
    put(tmp_path, 'journal/recent.md', '---\ndate: 2026-10-10\ntier: daily\n---\nRecent.\n')
    policy = ExposurePolicy(
        ['journal/old.md', 'journal/recent.md'],
        journal_days=7,
        today=date(2026, 10, 15),
    )
    assert policy.journal_since == '2026-10-08'
    reader = CorpusReader(tmp_path, policy, today=date(2026, 10, 15))
    assert [e['id'] for e in reader.recent_journal()] == ['recent']

    manifest_path = tmp_path / 'Policy.json'
    manifest_path.write_text(json.dumps({
        'version': 1, 'layout': 'starter', 'allow': ['vision.md'], 'journal_days': 14,
    }), encoding='utf-8')
    loaded = load_policy_file(manifest_path)
    assert loaded.allow == ('vision.md',) and loaded.layout == 'starter' and loaded.journal_days == 14

    for bad in [
        {'version': 2, 'allow': []},
        {'allow': [], 'unknown': True},
        {'allow': [], 'journal_since': '2026-10-01', 'journal_days': 7},
        {'layout': 'invalid', 'allow': []},
    ]:
        manifest_path.write_text(json.dumps(bad), encoding='utf-8')
        with pytest.raises(CorpusError):
            load_policy_file(manifest_path)

    manifest_path.write_text('{"version": 1, "version": 1}', encoding='utf-8')
    with pytest.raises(CorpusError):
        load_policy_file(manifest_path)
